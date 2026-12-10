"""Build a static cross-repository engineering dashboard from explicit public targets."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from scripts.github_api import (
    ScanBudget,
    ScanBudgetExceeded,
    current_budget,
    open_response_with_rate_limit_retry,
    read_response_with_rate_limit_retry,
    use_budget,
)

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
CI_RUN_LIMIT = 20
MAX_ARTIFACT_ARCHIVE_BYTES = 12 * 1024 * 1024
MAX_ARTIFACT_ENTRIES = 100
MAX_ARTIFACT_ENTRY_BYTES = 3 * 1024 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 10 * 1024 * 1024
MAX_WATCH_REPORT_BYTES = 3 * 1024 * 1024
WATCH_REPORT_BASENAME = "watch-report.json"


class GitHubAPIError(RuntimeError):
    """Raised when GitHub returns an unusable dashboard source response."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def age_hours(value: Any, now: datetime | None = None) -> float | None:
    parsed = parse_time(value)
    if parsed is None:
        return None
    return max(0.0, ((now or utc_now()) - parsed).total_seconds() / 3600)


def safe_github_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.startswith("https://github.com/"):
        return None
    return value


def schema_version_at_least(value: Any, minimum: str) -> bool:
    try:
        current = tuple(int(part) for part in str(value).split("."))
        required = tuple(int(part) for part in minimum.split("."))
    except ValueError:
        return False
    return current >= required


def source_code_url(repository: str, commit_sha: Any, path: Any, line: Any) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
        return None
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha):
        return None
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return None
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return None
    encoded_path = quote(path, safe="/._-")
    return safe_github_url(f"https://github.com/{repository}/blob/{commit_sha}/{encoded_path}#L{line}")


def markdown_escape(value: Any) -> str:
    text = str(value if value is not None else "")
    for char in ("\\", chr(96), "*", "_", "{", "}", "[", "]", "<", ">", "(", ")", "#", "+", "-", ".", "!", "|"):
        text = text.replace(char, "\\" + char)
    return text


def parse_repositories(value: str) -> list[str]:
    """Parse an explicit owner/repository allowlist; never discover repositories."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("an explicit --repositories allowlist is required")
    repositories: list[str] = []
    seen: set[str] = set()
    for position, raw in enumerate(value.split(","), start=1):
        item = raw.strip()
        parts = item.split("/")
        if len(parts) != 2 or not re.fullmatch(r"[A-Za-z0-9-]+", parts[0]) or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1]):
            raise ValueError(f"invalid repository reference at allowlist position {position}")
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            repositories.append(item)
    if not repositories:
        raise ValueError("the explicit repository allowlist is empty")
    return repositories


def _request(path: str, token: str, params: dict[str, Any] | None = None) -> Request:
    if not path.startswith("/") or ".." in path:
        raise ValueError("invalid GitHub API path")
    query = f"?{urlencode(params)}" if params else ""
    return Request(
        f"{API_ROOT}{path}{query}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-engineering-dashboard",
        },
    )


def request_json(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    request = _request(path, token, params)
    try:
        payload = read_response_with_rate_limit_retry(request, timeout=30, opener=urlopen)
    except ScanBudgetExceeded:
        raise
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message}") from exc
    except URLError as exc:
        raise GitHubAPIError(f"GitHub API connection failed: {exc.reason}") from exc
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError("GitHub API returned invalid JSON") from exc


def request_bytes(path: str, token: str, max_bytes: int) -> bytes:
    request = _request(path, token)
    chunks: list[bytes] = []
    total = 0
    try:
        with open_response_with_rate_limit_retry(request, timeout=45, opener=urlopen) as response:
            declared = response.headers.get("Content-Length")
            if declared:
                try:
                    if int(declared) > max_bytes:
                        raise GitHubAPIError("artifact archive exceeds the download size limit")
                except ValueError:
                    pass
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise GitHubAPIError("artifact archive exceeds the download size limit")
                budget = current_budget()
                if budget is not None:
                    budget._check_time()
                chunks.append(chunk)
    except ScanBudgetExceeded:
        raise
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message}") from exc
    except URLError as exc:
        raise GitHubAPIError(f"GitHub artifact download failed: {exc.reason}") from exc
    return b"".join(chunks)


def collection(
    path: str,
    token: str,
    *,
    params: dict[str, Any] | None = None,
    max_pages_without_budget: int = 100,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch a complete paginated collection or raise with collected items and next page."""
    items: list[dict[str, Any]] = []
    query = dict(params or {})
    per_page = int(query.pop("per_page", PAGE_SIZE))
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else max_pages_without_budget
    page = 1
    while page <= max_pages:
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(path, token, {**query, "per_page": per_page, "page": page})
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.partial_items = items
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            exc = GitHubAPIError(f"invalid paginated response for {path} at page {page}")
            exc.partial_items = items
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        items.extend(payload)
        if len(payload) < per_page:
            return items, page
        page += 1
    if budget is not None:
        budget.exhausted_reason = budget.exhausted_reason or "pages"
    raise ScanBudgetExceeded(
        f"page budget reached for {path}",
        resource="pages",
        partial_items=items,
        next_page=page,
        pages_collected=page - 1,
    )


def coverage_record(
    *,
    status: str,
    source_mode: str,
    collected_at: str,
    item_count: int,
    pages_collected: int | None = None,
    next_page: int | None = None,
    error: str | None = None,
    source_timestamp: str | None = None,
    stale_after_hours: float = 24,
    now: datetime | None = None,
) -> dict[str, Any]:
    source_age = (
        None if source_mode == "none"
        else age_hours(source_timestamp, now) if source_mode == "cached_artifact"
        else age_hours(source_timestamp or collected_at, now)
    )
    freshness_status = (
        "live" if source_mode == "live"
        else "unknown" if source_mode == "cached_artifact" and source_age is None
        else "stale" if source_age is not None and source_age > stale_after_hours
        else "cached_fresh" if source_mode == "cached_artifact" and source_age is not None
        else "unknown"
    )
    return {
        "coverage": {
            "status": status,
            "item_count": item_count,
            "pages_collected": pages_collected,
            "next_page": next_page,
            "error": error,
        },
        "freshness": {
            "source_mode": source_mode,
            "collected_at": collected_at,
            "source_timestamp": source_timestamp,
            "source_age_hours": round(source_age, 3) if source_age is not None else None,
            "status": freshness_status,
            "stale_after_hours": stale_after_hours,
        },
    }


def _minimal_issue(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": item.get("number"),
        "title": item.get("title") or "Untitled issue",
        "state": item.get("state"),
        "author": (item.get("user") or {}).get("login") if isinstance(item.get("user"), dict) else None,
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "comments": item.get("comments"),
        "url": safe_github_url(item.get("html_url")),
    }


def _minimal_pull(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": item.get("number"),
        "title": item.get("title") or "Untitled pull request",
        "state": item.get("state"),
        "draft": bool(item.get("draft")),
        "author": (item.get("user") or {}).get("login") if isinstance(item.get("user"), dict) else None,
        "base_branch": (item.get("base") or {}).get("ref") if isinstance(item.get("base"), dict) else None,
        "head_branch": (item.get("head") or {}).get("ref") if isinstance(item.get("head"), dict) else None,
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "url": item.get("html_url"),
    }


def _minimal_run(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name") or (item.get("workflow") or {}).get("name"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "branch": item.get("head_branch"),
        "event": item.get("event"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "url": item.get("html_url"),
    }


def collect_live_category(
    full_name: str,
    token: str,
    category: str,
    stale_after_hours: float,
) -> dict[str, Any]:
    collected_at = utc_now().isoformat()
    if category == "issues":
        endpoint = f"/repos/{full_name}/issues"
        params = {"state": "open"}
    elif category == "pull_requests":
        endpoint = f"/repos/{full_name}/pulls"
        params = {"state": "open"}
    else:
        raise ValueError(f"unsupported live category: {category}")
    try:
        items, pages = collection(endpoint, token, params=params)
        if category == "issues":
            items = [item for item in items if "pull_request" not in item]
            normalized = [_minimal_issue(item) for item in items]
        else:
            normalized = [_minimal_pull(item) for item in items]
        latest = max(
            (item.get("updated_at") for item in normalized if item.get("updated_at")),
            default=None,
        )
        return {
            "items": normalized,
            **coverage_record(
                status="complete", source_mode="live", collected_at=collected_at,
                item_count=len(normalized), pages_collected=pages,
                source_timestamp=latest, stale_after_hours=stale_after_hours,
            ),
            "source_url": f"https://github.com/{full_name}/{'issues' if category == 'issues' else 'pulls'}",
        }
    except (ScanBudgetExceeded, GitHubAPIError) as exc:
        partial_items = getattr(exc, "partial_items", None) or []
        has_partial_coverage = bool(partial_items) or bool(getattr(exc, "pages_collected", 0))
        if category == "issues":
            partial = [item for item in partial_items if "pull_request" not in item]
            normalized = [_minimal_issue(item) for item in partial]
        else:
            normalized = [_minimal_pull(item) for item in partial_items]
        return {
            "items": normalized,
            **coverage_record(
                status="partial" if has_partial_coverage else "unavailable",
                source_mode="live" if has_partial_coverage else "none",
                collected_at=collected_at,
                item_count=len(normalized),
                pages_collected=getattr(exc, "pages_collected", None),
                next_page=getattr(exc, "next_page", None),
                error=str(exc),
                stale_after_hours=stale_after_hours,
            ),
            "source_url": f"https://github.com/{full_name}/{'issues' if category == 'issues' else 'pulls'}",
        }


def collect_ci_snapshot(full_name: str, token: str, stale_after_hours: float) -> dict[str, Any]:
    collected_at = utc_now().isoformat()
    budget = current_budget()
    try:
        if budget is not None:
            budget.consume_page()
        payload = request_json(
            f"/repos/{full_name}/actions/runs", token,
            {"per_page": CI_RUN_LIMIT, "page": 1},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise GitHubAPIError("workflow runs response is missing workflow_runs array")
        runs = [_minimal_run(item) for item in payload["workflow_runs"] if isinstance(item, dict)]
        latest = max((item.get("updated_at") for item in runs if item.get("updated_at")), default=None)
        return {
            "items": runs,
            "total_count_reported": payload.get("total_count"),
            **coverage_record(
                status="snapshot", source_mode="live", collected_at=collected_at,
                item_count=len(runs), pages_collected=1, source_timestamp=latest,
                stale_after_hours=stale_after_hours,
            ),
            "source_url": f"https://github.com/{full_name}/actions",
            "scope": f"latest_{CI_RUN_LIMIT}_workflow_runs",
        }
    except (ScanBudgetExceeded, GitHubAPIError) as exc:
        return {
            "items": [],
            "total_count_reported": None,
            **coverage_record(
                status="partial" if getattr(exc, "next_page", None) else "unavailable",
                source_mode="none", collected_at=collected_at,
                item_count=0, next_page=getattr(exc, "next_page", None),
                error=str(exc), stale_after_hours=stale_after_hours,
            ),
            "source_url": f"https://github.com/{full_name}/actions",
            "scope": f"latest_{CI_RUN_LIMIT}_workflow_runs",
        }


def find_latest_watcher_artifact(full_name: str, token: str) -> dict[str, Any] | None:
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    for page in range(1, max_pages + 1):
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(
                f"/repos/{full_name}/actions/artifacts", token,
                {"per_page": PAGE_SIZE, "page": page},
            )
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            exc = GitHubAPIError("artifact listing response is missing artifacts array")
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        matches = [
            item for item in payload["artifacts"]
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"].startswith("repository-activity-")
            and not item.get("expired", False)
        ]
        if matches:
            return max(matches, key=lambda item: parse_time(item.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc))
        if len(payload["artifacts"]) < PAGE_SIZE:
            return None
    if budget is not None:
        budget.exhausted_reason = budget.exhausted_reason or "pages"
    raise ScanBudgetExceeded(
        "artifact search reached the configured page budget",
        resource="pages", next_page=max_pages + 1, pages_collected=max_pages,
    )


def read_watcher_report(archive_bytes: bytes) -> dict[str, Any]:
    """Read a bounded watcher JSON report from an artifact ZIP without extracting files."""
    if len(archive_bytes) > MAX_ARTIFACT_ARCHIVE_BYTES:
        raise ValueError("artifact ZIP exceeds the compressed size limit")
    try:
        with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARTIFACT_ENTRIES:
                raise ValueError("artifact ZIP exceeds the entry-count limit")
            total = 0
            report_info = None
            for info in infos:
                if info.is_dir():
                    continue
                if info.file_size > MAX_ARTIFACT_ENTRY_BYTES:
                    raise ValueError("artifact ZIP contains an oversized entry")
                total += info.file_size
                if total > MAX_ARTIFACT_TOTAL_BYTES:
                    raise ValueError("artifact ZIP exceeds the total uncompressed size limit")
                if Path(info.filename).name == WATCH_REPORT_BASENAME:
                    report_info = info
            if report_info is None:
                raise ValueError("artifact ZIP does not contain watch-report.json")
            if report_info.file_size > MAX_WATCH_REPORT_BYTES:
                raise ValueError("watch-report.json exceeds the JSON size limit")
            report_chunks: list[bytes] = []
            report_size = 0
            with archive.open(report_info, "r") as report_stream:
                while True:
                    chunk = report_stream.read(64 * 1024)
                    if not chunk:
                        break
                    report_size += len(chunk)
                    if report_size > MAX_WATCH_REPORT_BYTES:
                        raise ValueError("watch-report.json exceeds the decompressed JSON size limit")
                    report_chunks.append(chunk)
            payload = json.loads(b"".join(report_chunks).decode("utf-8"))
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"watcher artifact could not be parsed: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("watcher report is missing its events array")
    return payload


def extract_typed_findings(
    report: dict[str, Any],
    repository: str,
    artifact: dict[str, Any],
    stale_after_hours: float,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    now = now or utc_now()
    created_at = artifact.get("created_at")
    age = age_hours(created_at, now)
    freshness_status = "stale" if age is not None and age > stale_after_hours else "cached_fresh" if age is not None else "unknown"
    workflow_run = artifact.get("workflow_run") if isinstance(artifact.get("workflow_run"), dict) else {}
    workflow_run_id = workflow_run.get("id")
    artifact_run_url = safe_github_url(workflow_run.get("html_url")) or (
        f"https://github.com/{repository}/actions/runs/{workflow_run_id}"
        if isinstance(workflow_run_id, int) else None
    )
    findings: list[dict[str, Any]] = []
    bundle_count = 0
    unsupported_bundle_count = 0
    invalid_bundle_count = 0
    invalid_finding_count = 0
    for event in report.get("events", []):
        if not isinstance(event, dict) or str(event.get("repository", "")).casefold() != repository.casefold():
            continue
        summary = event.get("summary") if isinstance(event.get("summary"), dict) else {}
        incident = summary.get("incident") if isinstance(summary.get("incident"), dict) else {}
        bundle = incident.get("finding_bundle")
        if not isinstance(bundle, dict):
            continue
        if bundle.get("schema_version") != "1.0":
            unsupported_bundle_count += 1
            continue
        if any(not isinstance(bundle.get(name), list) for name in (
            "evidence", "observations", "interpretations", "recommendations", "evaluations",
        )):
            invalid_bundle_count += 1
            continue
        bundle_count += 1
        evaluations = {
            item.get("finding_id"): item
            for item in bundle["evaluations"]
            if isinstance(item, dict) and isinstance(item.get("finding_id"), str)
        }
        evidence_by_id = {
            item.get("evidence_id"): item
            for item in bundle["evidence"]
            if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
        }
        allowed_types = {
            "observations": {"observation", "verified_outcome"},
            "interpretations": {"derived_result", "hypothesis"},
            "recommendations": {"recommendation"},
        }
        for category, accepted_types in allowed_types.items():
            records = bundle.get(category, [])
            if not isinstance(records, list):
                continue
            for finding in records:
                if (
                    not isinstance(finding, dict)
                    or not isinstance(finding.get("finding_id"), str)
                    or not isinstance(finding.get("claim"), str)
                    or finding.get("finding_type") not in accepted_types
                ):
                    invalid_finding_count += 1
                    continue
                confidence = finding.get("confidence")
                refs = finding.get("evidence_refs", [])
                limitations = finding.get("limitations", [])
                if (
                    not isinstance(confidence, dict)
                    or not isinstance(confidence.get("level"), str)
                    or not isinstance(refs, list)
                    or any(not isinstance(ref, str) or ref not in evidence_by_id for ref in refs)
                    or not isinstance(limitations, list)
                    or any(not isinstance(item, str) for item in limitations)
                ):
                    invalid_finding_count += 1
                    continue
                evaluation = evaluations.get(finding["finding_id"], {})
                evidence_links = []
                for evidence_id in refs:
                    evidence_record = evidence_by_id.get(evidence_id, {})
                    evidence_source = evidence_record.get("source") if isinstance(evidence_record.get("source"), dict) else {}
                    run_url = safe_github_url(
                        evidence_source.get("workflow_run_url") or evidence_source.get("url")
                    )
                    code_url = source_code_url(
                        repository, incident.get("head_sha"),
                        evidence_source.get("path"), evidence_source.get("line"),
                    )
                    evidence_url = code_url or run_url
                    if evidence_url:
                        evidence_links.append({
                            "evidence_id": evidence_id,
                            "url": evidence_url,
                            "workflow_run_url": run_url,
                            "path": evidence_source.get("path"),
                            "line": evidence_source.get("line"),
                            "kind": evidence_record.get("kind"),
                            "status": evidence_record.get("status"),
                        })
                findings.append({
                    "repository": repository,
                    "category": category,
                    "finding_id": finding["finding_id"],
                    "finding_type": finding.get("finding_type"),
                    "claim": finding.get("claim"),
                    "confidence": confidence,
                    "evidence_refs": refs,
                    "evidence_links": evidence_links,
                    "limitations": limitations,
                    "validation_status": evaluation.get("status", "not_evaluated"),
                    "causality_established": evaluation.get("causality_established") is True,
                    "source_url": safe_github_url(event.get("url")) or safe_github_url(incident.get("run_url")),
                    "artifact_run_url": artifact_run_url,
                    "artifact_name": artifact.get("name"),
                    "artifact_created_at": created_at,
                    "source_mode": "cached_artifact",
                    "freshness_status": freshness_status,
                    "age_hours": round(age, 3) if age is not None else None,
                })
    report_status = report.get("scan_status", "unknown")
    coverage_status = (
        "partial" if report_status == "partial"
        else "complete" if report_status == "complete"
        else "unknown"
    )
    if bundle_count == 0:
        coverage_status = (
            "unsupported_schema"
            if unsupported_bundle_count or not schema_version_at_least(report.get("schema_version"), "1.2")
            else "invalid_bundle" if invalid_bundle_count
            else "no_typed_findings"
        )
    elif invalid_finding_count:
        coverage_status = "partial_invalid_records" if findings else "invalid_bundle"
    return findings, {
        "coverage_status": coverage_status,
        "bundle_count": bundle_count,
        "unsupported_bundle_count": unsupported_bundle_count,
        "invalid_bundle_count": invalid_bundle_count,
        "invalid_finding_count": invalid_finding_count,
        "finding_count": len(findings),
        "source_mode": "cached_artifact",
        "artifact_created_at": created_at,
        "artifact_age_hours": round(age, 3) if age is not None else None,
        "freshness_status": freshness_status,
        "stale_after_hours": stale_after_hours,
        "artifact_name": artifact.get("name"),
        "artifact_run_url": artifact_run_url,
        "source_url": f"https://github.com/{repository}/actions",
    }


def collect_agent_findings(
    full_name: str,
    token: str,
    stale_after_hours: float,
) -> dict[str, Any]:
    collected_at = utc_now().isoformat()
    try:
        artifact = find_latest_watcher_artifact(full_name, token)
        if artifact is None:
            return {
                "items": [],
                **coverage_record(
                    status="not_found", source_mode="none", collected_at=collected_at,
                    item_count=0, stale_after_hours=stale_after_hours,
                ),
                "artifact": None,
                "source_url": f"https://github.com/{full_name}/actions",
            }
        artifact_id = artifact.get("id")
        if not isinstance(artifact_id, int):
            raise GitHubAPIError("watcher artifact is missing its numeric ID")
        archive_bytes = request_bytes(
            f"/repos/{full_name}/actions/artifacts/{artifact_id}/zip",
            token, MAX_ARTIFACT_ARCHIVE_BYTES,
        )
        report = read_watcher_report(archive_bytes)
        findings, metadata = extract_typed_findings(
            report, full_name, artifact, stale_after_hours,
        )
        return {
            "items": findings,
            **coverage_record(
                status=metadata["coverage_status"],
                source_mode="cached_artifact",
                collected_at=collected_at,
                item_count=len(findings),
                source_timestamp=artifact.get("created_at"),
                stale_after_hours=stale_after_hours,
            ),
            "artifact": metadata,
            "source_url": metadata["source_url"],
        }
    except (ScanBudgetExceeded, GitHubAPIError, ValueError) as exc:
        return {
            "items": [],
            **coverage_record(
                status="unavailable", source_mode="none", collected_at=collected_at,
                item_count=0, next_page=getattr(exc, "next_page", None),
                error=str(exc), stale_after_hours=stale_after_hours,
            ),
            "artifact": None,
            "source_url": f"https://github.com/{full_name}/actions",
        }


def collect_repository(
    full_name: str,
    token: str,
    stale_after_hours: float,
) -> dict[str, Any]:
    repository = request_json(f"/repos/{full_name}", token)
    if not isinstance(repository, dict) or repository.get("full_name", "").casefold() != full_name.casefold():
        raise GitHubAPIError("repository metadata did not match the explicit target")
    if repository.get("private") is not False:
        return {
            "repository": None,
            "status": "skipped_private_or_visibility_unknown",
            "reason": "only repositories confirmed public are included in this public dashboard",
            "categories": {},
        }
    categories: dict[str, Any] = {}
    for category in ("issues", "pull_requests"):
        budget = current_budget()
        if budget is not None and budget.exhausted:
            categories[category] = {
                "items": [],
                **coverage_record(
                    status="deferred", source_mode="none", collected_at=utc_now().isoformat(),
                    item_count=0, error=f"global {budget.exhausted_reason} budget exhausted",
                    stale_after_hours=stale_after_hours,
                ),
                "source_url": f"https://github.com/{full_name}/{'issues' if category == 'issues' else 'pulls'}",
            }
        else:
            categories[category] = collect_live_category(full_name, token, category, stale_after_hours)
    budget = current_budget()
    if budget is not None and budget.exhausted:
        categories["ci"] = {
            "items": [],
            **coverage_record(
                status="deferred", source_mode="none", collected_at=utc_now().isoformat(),
                item_count=0, error=f"global {budget.exhausted_reason} budget exhausted",
                stale_after_hours=stale_after_hours,
            ),
            "source_url": f"https://github.com/{full_name}/actions",
            "scope": f"latest_{CI_RUN_LIMIT}_workflow_runs",
        }
    else:
        categories["ci"] = collect_ci_snapshot(full_name, token, stale_after_hours)
    budget = current_budget()
    if budget is not None and budget.exhausted:
        categories["agent_findings"] = {
            "items": [],
            **coverage_record(
                status="deferred", source_mode="none", collected_at=utc_now().isoformat(),
                item_count=0, error=f"global {budget.exhausted_reason} budget exhausted",
                stale_after_hours=stale_after_hours,
            ),
            "artifact": None,
            "source_url": f"https://github.com/{full_name}/actions",
        }
    else:
        categories["agent_findings"] = collect_agent_findings(full_name, token, stale_after_hours)
    return {
        "repository": {
            "full_name": full_name,
            "url": safe_github_url(repository.get("html_url")) or f"https://github.com/{full_name}",
            "default_branch": repository.get("default_branch"),
            "description": repository.get("description"),
        },
        "status": "partial" if any(
            item["coverage"]["status"] in {
                "partial", "unavailable", "deferred", "not_found", "unsupported_schema", "invalid_bundle", "partial_invalid_records", "unknown",
            } or item["freshness"]["status"] == "stale"
            for item in categories.values()
        ) else "complete",
        "categories": categories,
    }


def collect_dashboard(
    repositories: list[str],
    token: str,
    stale_after_hours: float,
    budget: ScanBudget,
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    deferred_inputs: list[int] = []
    with use_budget(budget):
        for index, full_name in enumerate(repositories, start=1):
            if budget.exhausted:
                deferred_inputs.extend(range(index, len(repositories) + 1))
                break
            try:
                budget.consume_repository()
                records.append(collect_repository(full_name, token, stale_after_hours))
            except ScanBudgetExceeded as exc:
                records.append({
                    "repository": None,
                    "status": "deferred",
                    "input_index": index,
                    "reason": str(exc),
                    "categories": {},
                })
                deferred_inputs.extend(range(index, len(repositories) + 1))
                break
            except (GitHubAPIError, ValueError) as exc:
                records.append({
                    "repository": None,
                    "status": "unavailable",
                    "input_index": index,
                    "reason": str(exc),
                    "categories": {},
                })
    generated_at = utc_now().isoformat()
    return {
        "schema_version": "1.0",
        "dashboard_type": "cross_repository_engineering_activity",
        "generated_at": generated_at,
        "authorized_repository_count": len(repositories),
        "processed_repository_count": sum(bool(item.get("repository")) for item in records),
        "deferred_input_positions": deferred_inputs,
        "repositories": records,
        "budget": budget.snapshot(),
        "scope": {
            "repository_selection": "explicit_allowlist_only",
            "issues": "open_issues_only",
            "pull_requests": "open_pull_requests_only",
            "ci": f"latest_{CI_RUN_LIMIT}_workflow_runs_per_repository",
            "agent_findings": "latest_unexpired_repository_activity_artifact_with_typed_findings",
            "private_repositories": "skipped_to_prevent_public_artifact_disclosure",
        },
    }


def render_markdown(dashboard: dict[str, Any]) -> str:
    lines = [
        "# Cross-repository engineering dashboard",
        "",
        f"- Generated: {dashboard['generated_at']}",
        f"- Explicitly authorized repositories: {dashboard['authorized_repository_count']}",
        f"- Processed public repositories: {dashboard['processed_repository_count']}",
        f"- Deferred allowlist positions: {dashboard['deferred_input_positions'] or 'none'}",
        f"- Budget usage: {json.dumps(dashboard['budget']['used'], sort_keys=True)}",
        "",
    ]
    for record in dashboard["repositories"]:
        repository = record.get("repository")
        if not repository:
            lines.extend([
                f"## Repository input {record.get('input_index', '?')}: {record.get('status', 'unavailable')}",
                "",
                record.get("reason", "No repository metadata available."),
                "",
            ])
            continue
        full_name = repository["full_name"]
        lines.extend([f"## [{full_name}]({repository['url']})", "", f"- Overall status: {record['status']}"])
        for category_name, category in record["categories"].items():
            coverage = category["coverage"]
            freshness = category["freshness"]
            lines.extend([
                "",
                f"### {category_name.replace('_', ' ').title()}",
                f"- Coverage: {coverage['status']} ({coverage['item_count']} item(s))",
                f"- Source mode: {freshness['source_mode']}",
                f"- Freshness: {freshness['status']} (source age hours: {freshness['source_age_hours']})",
                f"- Source: {category.get('source_url') or 'unavailable'}",
            ])
            if coverage.get("next_page"):
                lines.append(f"- Next page deferred: {coverage['next_page']}")
            if coverage.get("error"):
                lines.append(f"- Coverage note: {coverage['error']}")
            if category_name == "agent_findings" and category.get("artifact"):
                lines.append(f"- Artifact: {category['artifact'].get('artifact_name')}")
                lines.append(f"- Artifact run: {category['artifact'].get('artifact_run_url')}")
            for item in category.get("items", []):
                if category_name == "agent_findings":
                    confidence = item.get("confidence") or {}
                    source_url = safe_github_url(item.get("source_url"))
                    source_label = f"[source run]({source_url})" if source_url else "source unavailable"
                    lines.append(
                        f"- {markdown_escape(item.get('category'))}: {markdown_escape(item.get('claim'))} "
                        f"(confidence {markdown_escape(confidence.get('level', 'unknown'))}; "
                        f"validation {markdown_escape(item.get('validation_status'))}; {source_label})"
                    )
                    for evidence_link in item.get("evidence_links", []):
                        evidence_url = safe_github_url(evidence_link.get("url"))
                        evidence_label = evidence_link.get("path") or evidence_link.get("evidence_id")
                        if evidence_link.get("line") is not None:
                            evidence_label = f"{evidence_label}:{evidence_link['line']}"
                        if evidence_url:
                            lines.append(
                                f"  - Evidence: [{markdown_escape(evidence_label)}]({evidence_url}) "
                                f"({markdown_escape(evidence_link.get('status', 'unknown'))})"
                            )
                    for limitation in item.get("limitations", []):
                        lines.append(f"  - Limitation: {markdown_escape(limitation)}")
                else:
                    item_url = safe_github_url(item.get("url")) or safe_github_url(category.get("source_url"))
                    item_label = markdown_escape(item.get("title") or item.get("name") or "Untitled")
                    if item_url:
                        lines.append(
                            f"- [#{item.get('number') or item.get('id')}]({item_url}) "
                            f"{item_label} ({markdown_escape(item.get('status') or item.get('state') or 'unknown')})"
                        )
                    else:
                        lines.append(f"- {item_label}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_html(dashboard: dict[str, Any]) -> str:
    esc = lambda value: html.escape(str(value if value is not None else ""), quote=True)
    sections = []
    for record in dashboard["repositories"]:
        repository = record.get("repository")
        if not repository:
            sections.append(
                f"<section><h2>Repository input {esc(record.get('input_index'))}: "
                f"{esc(record.get('status'))}</h2><p>{esc(record.get('reason'))}</p></section>"
            )
            continue
        cards = []
        for name, category in record["categories"].items():
            coverage = category["coverage"]
            freshness = category["freshness"]
            items = []
            for item in category.get("items", []):
                if name == "agent_findings":
                    link = item.get("source_url")
                    label = item.get("claim") or item.get("finding_id")
                    confidence = item.get("confidence") if isinstance(item.get("confidence"), dict) else {}
                    meta = (
                        f"{item.get('finding_type')} · confidence {confidence.get('level', 'unknown')} · "
                        f"{item.get('validation_status')} · causality established: {item.get('causality_established')} · "
                        f"{item.get('freshness_status')}"
                    )
                else:
                    link = item.get("url")
                    label = item.get("title") or item.get("name") or item.get("id")
                    meta = item.get("status") or item.get("state") or "unknown"
                safe_link = safe_github_url(link)
                anchor = f'<a href="{esc(safe_link)}" rel="noreferrer">{esc(label)}</a>' if safe_link else esc(label)
                items.append(f"<li>{anchor}<small>{esc(meta)}</small></li>")
                if name == "agent_findings":
                    for evidence_link in item.get("evidence_links", []):
                        evidence_url = safe_github_url(evidence_link.get("url"))
                        evidence_label = evidence_link.get("path") or evidence_link.get("evidence_id")
                        if evidence_link.get("line") is not None:
                            evidence_label = f"{evidence_label}:{evidence_link['line']}"
                        if evidence_url:
                            items.append(
                                f'<li><a href="{esc(evidence_url)}" rel="noreferrer">Evidence: '
                                f'{esc(evidence_label)}</a></li>'
                            )
                    for limitation in item.get("limitations", []):
                        items.append(f"<li><small>Limitation: {esc(limitation)}</small></li>")
            artifact = category.get("artifact") or {}
            if name == "agent_findings" and artifact.get("artifact_run_url"):
                items.append(
                    f'<li><a href="{esc(artifact["artifact_run_url"])}" rel="noreferrer">Watcher artifact run</a></li>'
                )
            cards.append(
                f"<article><h3>{esc(name.replace('_', ' ').title())}</h3>"
                f"<p><strong>{esc(coverage['status'])}</strong> · {esc(coverage['item_count'])} item(s)</p>"
                f"<p>Source: {esc(freshness['source_mode'])} · Freshness: {esc(freshness['status'])} "
                f"(source age h: {esc(freshness['source_age_hours'])})</p>"
                f"<p><a href='{esc(category.get('source_url'))}'>Open source</a></p>"
                f"<ul>{''.join(items) or '<li>No records in this snapshot.</li>'}</ul></article>"
            )
        sections.append(
            f"<section><h2><a href='{esc(safe_github_url(repository['url']) or '')}'>{esc(repository['full_name'])}</a></h2>"
            f"<p>Overall coverage: {esc(record['status'])}</p><div class='grid'>{''.join(cards)}</div></section>"
        )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Engineering Activity Dashboard</title>
<style>
body{{font:15px system-ui,sans-serif;margin:2rem;max-width:1400px;color:#20242a;background:#f5f7fa}}
header,section{{background:#fff;border:1px solid #dce2e8;border-radius:12px;padding:1.25rem;margin-bottom:1rem}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:1rem}}
article{{border:1px solid #e2e6eb;border-radius:8px;padding:1rem;min-width:0}}
h1,h2,h3{{margin-top:0}}a{{overflow-wrap:anywhere}}small{{display:block;color:#626b76;margin:.2rem 0 .7rem}}
ul{{padding-left:1.2rem}}li{{margin:.45rem 0}}
.meta{{color:#59636e}}
</style>
</head>
<body>
<header>
<h1>Cross-repository engineering dashboard</h1>
<p>Generated {esc(dashboard['generated_at'])}</p>
<p class="meta">Explicit allowlist: {esc(dashboard['authorized_repository_count'])} ·
Processed public repositories: {esc(dashboard['processed_repository_count'])} ·
Deferred inputs: {esc(dashboard['deferred_input_positions'])}</p>
<p class="meta">Budget usage: {esc(json.dumps(dashboard['budget']['used'], sort_keys=True))}</p>
</header>
{''.join(sections)}
</body>
</html>
"""


def write_dashboard(dashboard: dict[str, Any], output_dir: Path) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "engineering-dashboard.json"
    markdown_path = output_dir / "engineering-dashboard.md"
    html_path = output_dir / "engineering-dashboard.html"
    json_path.write_text(json.dumps(dashboard, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(dashboard), encoding="utf-8")
    html_path.write_text(render_html(dashboard), encoding="utf-8")
    return json_path, markdown_path, html_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repositories", required=True, help="Explicit comma-separated owner/repository allowlist")
    parser.add_argument("--output-dir", type=Path, default=Path("engineering-dashboard"))
    parser.add_argument("--stale-after-hours", type=float, default=24)
    parser.add_argument("--max-requests", type=int, default=500)
    parser.add_argument("--max-pages", type=int, default=200)
    parser.add_argument("--max-repositories", type=int, default=20)
    parser.add_argument("--max-elapsed-seconds", type=float, default=300)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("Dashboard generation failed: GITHUB_TOKEN is required", file=sys.stderr)
        return 1
    try:
        repositories = parse_repositories(args.repositories)
        if args.stale_after_hours <= 0:
            raise ValueError("stale-after-hours must be positive")
        budget = ScanBudget(
            max_requests=args.max_requests,
            max_pages=args.max_pages,
            max_repositories=args.max_repositories,
            max_elapsed_seconds=args.max_elapsed_seconds,
        )
        dashboard = collect_dashboard(repositories, token, args.stale_after_hours, budget)
        json_path, markdown_path, html_path = write_dashboard(dashboard, args.output_dir)
    except (GitHubAPIError, ScanBudgetExceeded, OSError, ValueError) as exc:
        print(f"Dashboard generation failed: {exc}", file=sys.stderr)
        return 1
    print(f"Authorized repositories: {dashboard['authorized_repository_count']}")
    print(f"Processed public repositories: {dashboard['processed_repository_count']}")
    print(f"Deferred inputs: {len(dashboard['deferred_input_positions'])}")
    print(f"JSON: {json_path}")
    print(f"Markdown: {markdown_path}")
    print(f"HTML: {html_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
