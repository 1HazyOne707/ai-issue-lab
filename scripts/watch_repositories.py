"""Collect repository activity and emit deduplicated, evidence-linked events.

INTEGRATION_STATUS (2026-12-18): STATIC_PLUS_OPT_IN_RUNTIME_EVIDENCE.
Failed-test handling calls code_intelligence.trace_test_to_source and stores
static results in incident.test_source_traces. Matching Tracer Tree artifacts
are separately provenance-checked before test-scoped runtime observations are
attached. See docs/tracer-tree-integration-status.md and
 docs/tracer-tree-ci-instrumentation.md.
"""
from __future__ import annotations

import argparse
import ast
import base64
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

if __package__:
    from .code_intelligence import (
        analyze_python_source, changed_python_symbols, extract_python_fixture_contexts,
        extract_python_symbol_contexts, trace_test_to_source,
    )
    from .replay_planning import collect_failed_investigation, select_replay
    from .runtime_evidence import ARTIFACT_NAME_PREFIX, parse_runtime_trace_archives
    from .evidence import build_incident_findings, diagnose_ci_failure
    from .attribution import rank_regression_candidates
else:
    from code_intelligence import (
        analyze_python_source, changed_python_symbols, extract_python_fixture_contexts,
        extract_python_symbol_contexts, trace_test_to_source,
    )
    from replay_planning import collect_failed_investigation, select_replay
    from runtime_evidence import ARTIFACT_NAME_PREFIX, parse_runtime_trace_archives
    from evidence import build_incident_findings, diagnose_ci_failure
    from attribution import rank_regression_candidates

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
FAILURE_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure", "stale"}
MAX_LOG_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_LOG_ARCHIVE_ENTRIES = 500
MAX_LOG_ENTRY_BYTES = 2 * 1024 * 1024
MAX_LOG_TOTAL_EXTRACTED_BYTES = 12 * 1024 * 1024
MAX_LOG_EXCERPT_CHARS = 6000

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"(?i)\bAuthorization\s*:\s*token\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|TOKEN|SECRET|API_KEY|ACCESS_KEY|CLIENT_SECRET)[A-Z0-9_]*)\b(\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.DOTALL),
)


class GitHubAPIError(RuntimeError):
    """Raised when GitHub returns an unusable API response."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback


def request_json(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    query = f"?{urlencode(params)}" if params else ""
    url = f"{API_ROOT}{path}{query}"
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-repository-watcher",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = response.read()
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message} ({path})") from exc
    except URLError as exc:
        raise GitHubAPIError(f"Could not reach GitHub API: {exc.reason} ({path})") from exc
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError(f"GitHub API returned invalid JSON ({path})") from exc


class _StripAuthorizationOnCrossHostRedirect(HTTPRedirectHandler):
    """Do not forward GitHub API credentials to a different redirect origin."""

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int | None]:
        parsed = urlsplit(url)
        return parsed.scheme.casefold(), (parsed.hostname or "").casefold(), parsed.port

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and self._origin(req.full_url) != self._origin(newurl):
            redirected.remove_header("Authorization")
        return redirected


def request_bytes(path: str, token: str) -> bytes:
    """Download a GitHub API response without leaking credentials across redirects."""
    request = Request(
        f"{API_ROOT}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-repository-watcher",
        },
    )
    try:
        opener = build_opener(_StripAuthorizationOnCrossHostRedirect())
        with opener.open(request, timeout=45) as response:
            declared_length = response.headers.get("Content-Length")
            if declared_length:
                try:
                    if int(declared_length) > MAX_LOG_ARCHIVE_BYTES:
                        raise GitHubAPIError("workflow log archive exceeds the download size limit")
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(min(64 * 1024, MAX_LOG_ARCHIVE_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_LOG_ARCHIVE_BYTES:
                    raise GitHubAPIError("workflow log archive exceeds the download size limit")
                chunks.append(chunk)
            return b"".join(chunks)
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message} ({path})") from exc
    except URLError as exc:
        raise GitHubAPIError(f"Could not reach GitHub API: {exc.reason} ({path})") from exc


def fetch_workflow_jobs(full_name: str, run_id: int, token: str, *, run_attempt: int | None = None) -> list[dict[str, Any]]:
    path = (f"/repos/{full_name}/actions/runs/{run_id}/attempts/{run_attempt}/jobs"
            if run_attempt is not None else f"/repos/{full_name}/actions/runs/{run_id}/jobs")
    jobs: list[dict[str, Any]] = []
    for page in range(1, 101):
        payload = request_json(
            path, token,
            {"per_page": PAGE_SIZE, "page": page},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise GitHubAPIError("workflow jobs response is missing jobs array")
        page_jobs = [job for job in payload["jobs"] if isinstance(job, dict)]
        if run_attempt is not None and any(
            job.get("run_attempt") is not None and job.get("run_attempt") != run_attempt
            for job in page_jobs
        ):
            raise GitHubAPIError("workflow jobs response contains a different run attempt")
        jobs.extend(page_jobs)
        if len(page_jobs) < PAGE_SIZE:
            return jobs
    raise GitHubAPIError("workflow jobs pagination reached the 100-page safety limit")


def fetch_tracer_tree_runtime_evidence(
    full_name: str,
    token: str,
    run: dict[str, Any],
    failed_test_ids: set[str],
    *,
    artifact_provenance: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch and validate opt-in Tracer Tree artifacts attached to this exact Actions run."""
    run_id = run.get("id")
    head_sha = run.get("head_sha")
    if not isinstance(run_id, int) or not isinstance(head_sha, str) or not head_sha:
        return {"status": "missing_incident_identity", "failed_tests": []}
    if not failed_test_ids:
        return {"status": "no_failed_test_ids", "failed_tests": []}

    all_artifacts: list[dict[str, Any]] = []
    listing_incomplete = False
    for page in range(1, 11):
        payload = request_json(
            f"/repos/{full_name}/actions/runs/{run_id}/artifacts", token,
            {"per_page": 100, "page": page},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            raise GitHubAPIError("workflow runtime artifact response is missing artifacts array")
        page_artifacts = [item for item in payload["artifacts"] if isinstance(item, dict)]
        all_artifacts.extend(page_artifacts)
        if len(page_artifacts) < 100:
            break
        if page == 10:
            listing_incomplete = True

    matching = []
    for artifact in all_artifacts:
        if not isinstance(artifact, dict):
            continue
        name = artifact.get("name")
        if not isinstance(name, str) or not name.startswith(ARTIFACT_NAME_PREFIX):
            continue
        if artifact.get("expired") is True:
            continue
        workflow_run = artifact.get("workflow_run")
        if isinstance(workflow_run, dict) and workflow_run.get("id") not in (None, run_id):
            continue
        if not isinstance(artifact.get("id"), int):
            continue
        matching.append(artifact)

    if not matching:
        return {
            "status": "not_provided",
            "repository": full_name,
            "commit_sha": head_sha,
            "run_id": run_id,
            "failed_tests": [],
        }

    archives: list[bytes] = []
    archive_provenance: list[dict[str, Any]] = []
    artifact_names: list[str] = []
    total_downloaded = 0
    incomplete = listing_incomplete or len(matching) > 20
    for artifact in matching[:20]:
        provenance = (artifact_provenance or {}).get(artifact["id"])
        # Artifact JSON cannot establish its own tested commit or originating job.
        if not provenance:
            return {"status": "unverified_checkout", "failed_tests": []}
        size = artifact.get("size_in_bytes")
        if isinstance(size, int) and size > MAX_LOG_ARCHIVE_BYTES:
            incomplete = True
            continue
        archive = request_bytes(
            f"/repos/{full_name}/actions/artifacts/{artifact['id']}/zip", token,
        )
        total_downloaded += len(archive)
        if total_downloaded > MAX_LOG_ARCHIVE_BYTES:
            incomplete = True
            break
        archives.append(archive)
        archive_provenance.append(provenance)
        artifact_names.append(artifact.get("name", ""))

    parsed = parse_runtime_trace_archives(
        archives,
        expected_repository=full_name,
        expected_commit_sha=head_sha,
        expected_run_id=run_id,
        expected_run_attempt=run.get("run_attempt") if isinstance(run.get("run_attempt"), int) else None,
        failed_test_ids=failed_test_ids,
        expected_event=run.get("event") or "",
        archive_provenance=archive_provenance,
    )
    parsed["artifact_names"] = artifact_names
    if incomplete:
        parsed["status"] = "partial"
    return parsed


def _normalise_log_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def redact_sensitive_text(value: str) -> str:
    """Apply best-effort redaction to common credential formats before persistence."""
    redacted = value
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 2:
            redacted = pattern.sub(r"\1\2[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def redact_context_excerpts(value: Any) -> Any:
    """Recursively redact source excerpts before structured context is persisted."""
    if isinstance(value, dict):
        return {
            key: redact_sensitive_text(item) if key == "excerpt" and isinstance(item, str)
            else redact_context_excerpts(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_context_excerpts(item) for item in value]
    return value


def _normalize_job_log_line(line: str) -> str:
    line = re.sub(r"\x1b\[[0-9;]*m", "", line)
    return re.sub(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z\s*", "", line)


def _is_test_failure_line(line: str) -> bool:
    normalized = _normalize_job_log_line(line)
    return bool(_PYTEST_FAILURE_NODEID.match(normalized) or _UNITTEST_FAILURE.match(normalized))


def _bounded_job_log_excerpt(lines: list[str]) -> str:
    """Reserve budget for failure identities before selecting nearby/tail lines."""
    failure_positions = [index for index, line in enumerate(lines) if _is_test_failure_line(line)]
    if not failure_positions:
        return "\n".join(lines[-80:])[-MAX_LOG_EXCERPT_CHARS:]
    last_failure = failure_positions[-1]
    priority = list(reversed(failure_positions))
    priority += list(range(len(lines) - 1, max(-1, len(lines) - 31), -1))
    priority += list(range(last_failure - 1, max(-1, last_failure - 36), -1))
    priority += list(range(last_failure + 1, min(len(lines), last_failure + 6)))
    selected: dict[int, str] = {}
    remaining = MAX_LOG_EXCERPT_CHARS
    for index in priority:
        if index in selected or remaining <= 1:
            continue
        line = lines[index]
        if len(line) + 1 > remaining:
            if index in failure_positions:
                line = line[:remaining - 1]
            else:
                continue
        selected[index] = line
        remaining -= len(line) + 1
    return "\n".join(selected[index] for index in sorted(selected))


def _failed_identity_summary(lines: list[str]) -> str:
    """Retain node identities independently of the display excerpt budget.

    Input has already been bounded and redacted; keep only failure-summary lines.
    """
    return "\n".join(line for line in lines if _is_test_failure_line(line))


def _artifact_provenance_from_job_log(
    archive: bytes, repository: str, job: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    """Corroborate the exact target checkout and upload ID in the failed job log.

    Only a unique logged target-repository checkout is accepted. A second
    different checkout, an unavailable log or a ZIP of isolated steps cannot
    establish this association. Repository actions can still print arbitrary
    text; this is corroborating CI evidence, not cryptographic attestation.
    """
    if (len(archive) > MAX_LOG_ENTRY_BYTES or zipfile.is_zipfile(io.BytesIO(archive))
            or not isinstance(job.get("id"), int)):
        return {}
    text = redact_sensitive_text(archive.decode("utf-8-sig", errors="replace"))
    raw_lines = text.splitlines()
    lines = [_normalize_job_log_line(line).strip() for line in raw_lines]
    checkouts: set[str] = set()
    target_checkout = False
    uploads: set[int] = set()
    for index, line in enumerate(lines):
        if line.startswith("Syncing repository: "):
            target_checkout = line.removeprefix("Syncing repository: ").casefold() == repository.casefold()
        elif target_checkout and re.fullmatch(r"\[command\].*git(?:\.exe)? log -1 --format=%H", line):
            if index + 1 < len(lines) and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", lines[index + 1]):
                checkouts.add(lines[index + 1].casefold())
            target_checkout = False
        match = re.fullmatch(r"Artifact tracer-tree-runtime-.* successfully finalized\. Artifact ID (\d+)", line)
        if match:
            uploads.add(int(match.group(1)))
    if len(checkouts) != 1:
        return {}
    failures = extract_failed_test_nodeids([{"excerpt": _failed_identity_summary(raw_lines), "job": job.get("name")}])
    nodeids = {record["nodeid"] for record in failures if record["framework"] == "pytest"}
    if not nodeids:
        return {}
    return {artifact_id: {"artifact_id": artifact_id, "job_id": job["id"],
                         "tested_commit_sha": next(iter(checkouts)), "failed_test_ids": nodeids}
            for artifact_id in uploads}


def extract_failed_log_excerpts(archive: bytes, failed_jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract bounded, redacted excerpts from GitHub's plain-text job logs.

    ZIP handling remains supported for previously archived watcher evidence, while
    the Actions job-log endpoint currently returns one plain-text log per job.
    """
    if len(archive) > MAX_LOG_ARCHIVE_BYTES:
        raise GitHubAPIError("workflow log response exceeds the download size limit")
    if not zipfile.is_zipfile(io.BytesIO(archive)):
        excerpts: list[dict[str, Any]] = []
        extracted_bytes = 0
        for job in failed_jobs:
            job_name = str(job.get("name") or "")
            failed_steps = [
                str(step.get("name") or "") for step in job.get("steps", [])
                if isinstance(step, dict) and step.get("conclusion") in FAILURE_CONCLUSIONS
            ]
            remaining = MAX_LOG_TOTAL_EXTRACTED_BYTES - extracted_bytes
            read_limit = min(MAX_LOG_ENTRY_BYTES, remaining)
            if read_limit <= 0 or len(archive) > read_limit:
                excerpts.append({
                    "job": redact_sensitive_text(job_name),
                    "step": redact_sensitive_text("; ".join(failed_steps) or "Job log"),
                    "file": "job.log", "excerpt": "", "status": "truncated",
                    "redaction_status": "best_effort",
                })
                continue
            extracted_bytes += len(archive)
            lines = redact_sensitive_text(archive.decode("utf-8-sig", errors="replace")).splitlines()
            excerpt = _bounded_job_log_excerpt(lines)
            excerpts.append({
                "job": redact_sensitive_text(job_name),
                "step": redact_sensitive_text("; ".join(failed_steps) or "Job log"),
                "file": "job.log",
                "excerpt": excerpt,
                "failure_summary": _failed_identity_summary(lines),
                "status": "available",
                "redaction_status": "best_effort",
            })
        return excerpts

    excerpts: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            entries = [info for info in bundle.infolist() if not info.is_dir()]
            if len(entries) > MAX_LOG_ARCHIVE_ENTRIES:
                raise GitHubAPIError("workflow log archive contains too many entries")
            extracted_bytes = 0
            for job in failed_jobs:
                job_name = str(job.get("name") or "")
                job_key = _normalise_log_name(job_name)
                if not job_key:
                    continue
                failed_steps = [
                    str(step.get("name") or "") for step in job.get("steps", [])
                    if isinstance(step, dict) and step.get("conclusion") in FAILURE_CONCLUSIONS
                ]
                job_entries = [info for info in entries if job_key in _normalise_log_name(info.filename)]
                for step_name in failed_steps:
                    step_key = _normalise_log_name(step_name)
                    matches = [info for info in job_entries if step_key and step_key in _normalise_log_name(info.filename)]
                    for info in matches[:2]:
                        remaining = MAX_LOG_TOTAL_EXTRACTED_BYTES - extracted_bytes
                        read_limit = min(MAX_LOG_ENTRY_BYTES, remaining)
                        if read_limit <= 0 or info.file_size > read_limit:
                            excerpts.append({
                                "job": redact_sensitive_text(job_name),
                                "step": redact_sensitive_text(step_name),
                                "file": redact_sensitive_text(info.filename),
                                "excerpt": "",
                                "status": "truncated",
                                "redaction_status": "best_effort",
                            })
                            continue
                        try:
                            with bundle.open(info) as stream:
                                raw_content = stream.read(read_limit + 1)
                            extracted_bytes += len(raw_content)
                            if len(raw_content) > read_limit:
                                excerpts.append({
                                    "job": redact_sensitive_text(job_name),
                                    "step": redact_sensitive_text(step_name),
                                    "file": redact_sensitive_text(info.filename),
                                    "excerpt": "",
                                    "status": "truncated",
                                    "redaction_status": "best_effort",
                                })
                                continue
                        except (KeyError, OSError, RuntimeError, NotImplementedError):
                            continue
                        lines = redact_sensitive_text(raw_content.decode("utf-8", errors="replace")).splitlines()
                        excerpt = _bounded_job_log_excerpt(lines)
                        excerpts.append({
                            "job": redact_sensitive_text(job_name),
                            "step": redact_sensitive_text(step_name),
                            "file": redact_sensitive_text(info.filename),
                            "excerpt": excerpt,
                            "failure_summary": _failed_identity_summary(lines),
                            "status": "available",
                            "redaction_status": "best_effort",
                        })
    except (zipfile.BadZipFile, OSError) as exc:
        raise GitHubAPIError(f"workflow log archive could not be read: {exc}") from exc
    return excerpts


_SOURCE_LOCATION_PATTERNS = (
    re.compile(r'''File ["'](?P<path>[^"']+)["'], line (?P<line>\d+)'''),
    re.compile(r'''(?P<path>[A-Za-z0-9_./\\\\-]+\.(?:py|pyw|js|jsx|ts|tsx|mjs|cjs|go|rs|java|rb|php|cs|cpp|c|h)):(?P<line>\d+)(?::\d+)?'''),
)


def extract_source_locations(log_excerpts: list[dict[str, Any]], repository: str) -> list[dict[str, Any]]:
    """Extract safe repository-relative file/line references from stack traces."""
    repo_name = repository.rsplit("/", 1)[-1]
    locations: dict[tuple[str, int], dict[str, Any]] = {}
    for excerpt in log_excerpts:
        text = excerpt.get("excerpt")
        if not isinstance(text, str):
            continue
        for pattern in _SOURCE_LOCATION_PATTERNS:
            for match in pattern.finditer(text):
                raw_path = match.group("path").replace("\\", "/")
                marker = f"/{repo_name}/"
                if raw_path.startswith("/"):
                    index = raw_path.rfind(marker)
                    if index < 0:
                        continue
                    raw_path = raw_path[index + len(marker):]
                elif marker in raw_path:
                    raw_path = raw_path.rsplit(marker, 1)[-1]
                raw_path = raw_path.removeprefix("./").strip("/")
                parts = raw_path.split("/")
                if not raw_path or any(part in {"", ".", ".."} for part in parts):
                    continue
                if len(raw_path) > 240 or re.match(r"^[A-Za-z]:", raw_path):
                    continue
                try:
                    line_number = int(match.group("line"))
                except ValueError:
                    continue
                if line_number < 1:
                    continue
                locations.setdefault((raw_path, line_number), {
                    "path": raw_path, "line": line_number,
                    "job": excerpt.get("job"), "step": excerpt.get("step"),
                })
                if len(locations) >= 10:
                    return list(locations.values())
    return list(locations.values())


def fetch_pytest_conftest_sources(
    full_name: str, token: str, ref_sha: str, test_path: str, max_files: int = 12,
) -> dict[str, Any]:
    """Fetch applicable conftest.py files, nearest directory first, at the failed SHA."""
    parent = PurePosixPath(test_path).parent
    candidates: list[str] = []
    while str(parent) not in {".", ""} and len(candidates) < max_files:
        candidate = str(parent / "conftest.py")
        if candidate not in candidates:
            candidates.append(candidate)
        parent = parent.parent
    if len(candidates) < max_files and "conftest.py" not in candidates:
        candidates.append("conftest.py")

    sources: list[dict[str, str]] = []
    files: list[dict[str, str]] = []
    for path in candidates:
        try:
            payload = request_json(
                f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
                {"ref": ref_sha},
            )
        except GitHubAPIError as exc:
            message = str(exc)
            if "HTTP 404:" in message:
                files.append({"path": path, "status": "not_found"})
                continue
            files.append({"path": path, "status": "failed", "error": redact_sensitive_text(message)})
            continue
        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            files.append({"path": path, "status": "unavailable"})
            continue
        if payload.get("size", 0) > 512 * 1024:
            files.append({"path": path, "status": "too_large"})
            continue
        encoded = payload.get("content")
        if not isinstance(encoded, str):
            files.append({"path": path, "status": "unavailable"})
            continue
        try:
            source = base64.b64decode(encoded, validate=False).decode("utf-8", errors="replace")
        except (ValueError, UnicodeError):
            files.append({"path": path, "status": "decode_failed"})
            continue
        sources.append({"path": path, "source": source})
        files.append({"path": path, "status": "available"})
    status = "retrieved" if sources else "not_found"
    if any(item["status"] not in {"available", "not_found"} for item in files):
        status = "partial" if sources else "failed"
    return {"status": status, "sources": sources, "files": files, "execution": "not_executed"}


def fetch_source_contexts(
    full_name: str, token: str, ref_sha: str,
    log_excerpts: list[dict[str, Any]], context_lines: int = 8,
) -> list[dict[str, Any]]:
    """Retrieve bounded source context at the exact failed commit for log references."""
    contexts: list[dict[str, Any]] = []
    for location in extract_source_locations(log_excerpts, full_name):
        path = location["path"]
        payload = request_json(
            f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
            {"ref": ref_sha},
        )
        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            raise GitHubAPIError(f"source file response was not base64 content: {path}")
        if payload.get("size", 0) > 512 * 1024:
            contexts.append({**location, "status": "too_large", "source_url": payload.get("html_url")})
            continue
        encoded = payload.get("content")
        if not isinstance(encoded, str):
            raise GitHubAPIError(f"source file response omitted content: {path}")
        try:
            source = base64.b64decode(encoded, validate=False).decode("utf-8", errors="replace")
        except (ValueError, UnicodeError) as exc:
            raise GitHubAPIError(f"source file content could not be decoded: {path}") from exc
        source_lines = source.splitlines()
        line_number = location["line"]
        start = max(1, line_number - context_lines)
        end = min(len(source_lines), line_number + context_lines)
        excerpt = "\n".join(
            f"{index}: {source_lines[index - 1]}" for index in range(start, end + 1)
        )[:12000]
        source_url = f"https://github.com/{full_name}/blob/{ref_sha}/{quote(path, safe='/')}#L{line_number}"
        source_analysis = None
        scope_contexts = None
        fixture_contexts = None
        fixture_context_status = "not_applicable"
        fixture_source_files: list[dict[str, str]] = []
        context_role = "stack_trace_source"
        if path.endswith(".py"):
            source_analysis = analyze_python_source(path, source, line_number)
            if source_analysis.get("status") == "parsed":
                scopes = source_analysis.get("scope") or []
                if scopes:
                    context_role = (
                        "test_fixture" if _is_test_source_path(path)
                        else "stack_trace_implementation"
                    )
                    seeds = [scopes[-1]["name"]]
                    seeds.extend(
                        item.get("name") for item in source_analysis.get("calls_in_innermost_scope", [])
                        if isinstance(item, dict) and isinstance(item.get("name"), str)
                    )
                    scope_contexts = extract_python_symbol_contexts(path, source, seeds)
                    scope_contexts = redact_context_excerpts(scope_contexts)
                    if _is_test_source_path(path) and scopes[-1].get("kind") == "function":
                        conftest_result = fetch_pytest_conftest_sources(
                            full_name, token, ref_sha, path,
                        )
                        fixture_source_files = conftest_result["files"]
                        fixture_contexts = extract_python_fixture_contexts(
                            path, source, scopes[-1]["name"], conftest_result["sources"],
                        )
                        fixture_contexts = redact_context_excerpts(fixture_contexts)
                        for fixture_symbol in fixture_contexts.get("symbols", []):
                            fixture_path = fixture_symbol.get("path")
                            if isinstance(fixture_path, str):
                                fixture_symbol["source_url"] = (
                                    f"https://github.com/{full_name}/blob/{ref_sha}/{quote(fixture_path, safe='/')}#L{fixture_symbol.get('line', 1)}"
                                )
                        fixture_context_status = conftest_result["status"]
                        if fixture_contexts.get("status") in {"parsed", "partial", "partial_source_errors"}:
                            fixture_context_status = (
                                "partial"
                                if conftest_result["status"] == "partial"
                                or fixture_contexts.get("status") in {"partial", "partial_source_errors"}
                                or fixture_contexts.get("source_errors")
                                else "retrieved"
                            )
                        elif fixture_contexts.get("status") == "unresolved_fixtures":
                            fixture_context_status = "unresolved_fixtures"
                        elif fixture_contexts.get("status") == "no_matching_fixtures" and conftest_result["status"] == "retrieved":
                            fixture_context_status = "no_matching_fixtures"
        contexts.append({
            **location, "status": "available", "start_line": start,
            "end_line": end, "source_url": source_url,
            "excerpt": redact_sensitive_text(excerpt),
            "context_role": context_role,
            "source_analysis": source_analysis,
            "scope_contexts": scope_contexts,
            "fixture_contexts": fixture_contexts,
            "fixture_context_status": fixture_context_status,
            "fixture_source_files": fixture_source_files,
        })
    return contexts


_PYTEST_FAILURE_NODEID = re.compile(
    r"^\s*(?:FAILED|ERROR)\s+(?P<nodeid>(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py::[^\s]+)"
)
_UNITTEST_FAILURE = re.compile(
    r"^\s*(?:ERROR|FAIL):\s+(?P<method>[A-Za-z_][A-Za-z0-9_]*)\s+"
    r"\((?P<qualified>[A-Za-z_][A-Za-z0-9_.]*)\)\s*$"
)


def extract_failed_test_nodeids(log_excerpts: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Extract exact pytest node IDs and unittest failure/error test identities."""
    found: dict[str, dict[str, str]] = {}
    for excerpt in log_excerpts:
        text = "\n".join(value for key in ("failure_summary", "excerpt")
                         if isinstance(value := excerpt.get(key), str))
        for line in text.splitlines():
            normalized = _normalize_job_log_line(line)
            match = _PYTEST_FAILURE_NODEID.match(normalized)
            framework = "pytest"
            if match:
                nodeid = match.group("nodeid").rstrip(".,;:")
                test_file, test_id = nodeid.split("::", 1)
            else:
                unittest_match = _UNITTEST_FAILURE.match(normalized)
                if not unittest_match:
                    continue
                qualified = unittest_match.group("qualified").split(".")
                if len(qualified) < 3:
                    continue
                module_name = qualified[-3]
                class_name, method_name = qualified[-2:]
                if not module_name.startswith("test_"):
                    continue
                test_file = f"{module_name}.py"
                test_id = f"{class_name}::{method_name}"
                nodeid = f"{test_file}::{test_id}"
                framework = "unittest"
            if not test_file or not test_id or test_file.startswith("/"):
                continue
            parts = PurePosixPath(test_file).parts
            if any(part in {"", ".", ".."} for part in parts):
                continue
            found.setdefault(nodeid, {
                "nodeid": nodeid, "test_file": test_file, "test_id": test_id,
                "framework": framework,
                "job": str(excerpt.get("job") or ""),
                "step": str(excerpt.get("step") or ""),
            })
    return list(found.values())[:100]


def _pytest_nodeid_exists(source: str, test_id: str) -> bool:
    """Return whether a pytest function/method/class chain exists in Python source."""
    import ast

    parts = test_id.split("::")
    if not parts or any(not part for part in parts):
        return False
    # Pytest appends parameter IDs to the final callable name.
    parts[-1] = re.sub(r"\[.*\]$", "", parts[-1])
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"failed test source is not valid Python: {exc.msg}") from exc
    body = tree.body
    for index, name in enumerate(parts):
        wanted = (ast.ClassDef,) if index < len(parts) - 1 else (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        node = next((item for item in body if isinstance(item, wanted) and item.name == name), None)
        if node is None:
            return False
        if index < len(parts) - 1:
            if not isinstance(node, ast.ClassDef):
                return False
            body = node.body
    return True


def _fetch_python_source_at_revision(
    full_name: str, token: str, ref_sha: str, path: str,
) -> str | None:
    payload = request_json(
        f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
        {"ref": ref_sha},
    )
    if (not isinstance(payload, dict) or payload.get("encoding") != "base64"
            or not isinstance(payload.get("content"), str)
            or payload.get("size", 0) > 512 * 1024):
        return None
    try:
        return base64.b64decode(payload["content"], validate=False).decode("utf-8", errors="replace")
    except (ValueError, UnicodeError):
        return None


def trace_failed_tests(
    full_name: str, token: str, ref_sha: str,
    log_excerpts: list[dict[str, Any]], source_contexts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Trace verified pytest failures into implementation files referenced by the traceback."""
    traces: list[dict[str, Any]] = []
    implementation_cache: dict[str, str | None] = {}
    for failure in extract_failed_test_nodeids(log_excerpts):
        try:
            test_source = _fetch_python_source_at_revision(
                full_name, token, ref_sha, failure["test_file"],
            )
        except GitHubAPIError:
            test_source = None
        if test_source is None:
            traces.append({"nodeid": failure["nodeid"], "status": "test_source_unavailable"})
            continue
        test_name = failure["test_id"].split("::")[-1].split("[")[0]
        try:
            if not _pytest_nodeid_exists(test_source, failure["test_id"]):
                traces.append({"nodeid": failure["nodeid"], "status": "test_not_found_in_failed_commit_source"})
                continue
        except ValueError:
            traces.append({"nodeid": failure["nodeid"], "status": "test_source_parse_error"})
            continue
        implementation_contexts = [
            item for item in source_contexts
            if isinstance(item.get("path"), str) and item["path"].endswith(".py")
            and not _is_test_source_path(item["path"])
            and item.get("status") == "available"
        ][:10]
        if not implementation_contexts:
            traces.append({"nodeid": failure["nodeid"], "status": "implementation_source_not_identified"})
            continue
        for context in implementation_contexts:
            implementation_path = context["path"]
            if implementation_path not in implementation_cache:
                try:
                    implementation_cache[implementation_path] = _fetch_python_source_at_revision(
                        full_name, token, ref_sha, implementation_path,
                    )
                except GitHubAPIError:
                    implementation_cache[implementation_path] = None
            implementation_source = implementation_cache[implementation_path]
            if implementation_source is None:
                traces.append({
                    "nodeid": failure["nodeid"], "implementation_path": implementation_path,
                    "status": "implementation_source_unavailable",
                })
                continue
            trace = trace_test_to_source(
                test_source, test_name, implementation_source,
                PurePosixPath(implementation_path).stem,
                failure_line=context.get("line") if isinstance(context.get("line"), int) else None,
            )
            traces.append({
                "nodeid": failure["nodeid"], "test_file": failure["test_file"],
                "implementation_path": implementation_path,
                "status": trace.get("status"),
                "asserted_fields": trace.get("asserted_fields", []),
                "entrypoints": trace.get("entrypoints", []),
                "reachable_functions": trace.get("reachable_functions", []),
                "output_functions": trace.get("output_functions", []),
                "source_symbols": trace.get("source_symbols", []),
                "source_symbol_lines": trace.get("source_symbol_lines", {}),
                "asserted_names": trace.get("asserted_names", []),
                "monkeypatched_targets": trace.get("monkeypatched_targets", []),
                "observed_calls": trace.get("observed_calls", []),
                "unmatched_monkeypatch_targets": trace.get("unmatched_monkeypatch_targets", []),
                "failure_site": trace.get("failure_site"),
                "basis": "static AST and same-module call graph; target code not executed",
            })
    return traces


def _is_test_source_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = PurePosixPath(path).name
    return any(part in {"test", "tests"} for part in parts) or name.startswith("test_") or name.endswith("_test.py")


def fetch_pull_request_base_for_commit(
    full_name: str, token: str, ref_sha: str, branch: str | None = None,
) -> dict[str, Any] | None:
    """Find the PR associated with a failed commit when no prior workflow success exists."""
    payload = request_json(f"/repos/{full_name}/commits/{quote(ref_sha, safe='')}/pulls", token)
    if not isinstance(payload, list):
        raise GitHubAPIError("associated pull-request response was not a list")
    candidates = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        base = item.get("base") or {}
        head = item.get("head") or {}
        base_repo = (base.get("repo") or {}).get("full_name")
        if base_repo and base_repo.casefold() != full_name.casefold():
            continue
        if not isinstance(base.get("sha"), str) or not base.get("sha"):
            continue
        if branch and head.get("ref") != branch:
            continue
        candidates.append(item)
    if not candidates and branch:
        return fetch_pull_request_base_for_commit(full_name, token, ref_sha, None)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item.get("state") != "open", item.get("number", 0)))
    selected = candidates[0]
    base, head = selected.get("base") or {}, selected.get("head") or {}
    return {
        "number": selected.get("number"), "url": selected.get("html_url"),
        "state": selected.get("state"), "base_ref": base.get("ref"),
        "base_sha": base.get("sha"), "head_ref": head.get("ref"),
        "head_sha_at_collection": head.get("sha"),
        "base_sha_semantics": "pull_request_base_at_collection_time",
    }


def fetch_implementation_contexts(
    full_name: str, token: str, ref_sha: str,
    changed_files: list[dict[str, Any]], test_contexts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fetch changed production modules and the local definitions reached from failing tests."""
    seeds: list[str] = []
    for context in test_contexts:
        analysis = context.get("source_analysis") or {}
        scopes = analysis.get("scope") or []
        if scopes:
            seeds.append(scopes[-1].get("name", ""))
        seeds.extend(
            item.get("name", "") for item in analysis.get("calls_in_innermost_scope", [])
            if isinstance(item, dict)
        )
    seeds = list(dict.fromkeys(name for name in seeds if isinstance(name, str) and name))
    results: list[dict[str, Any]] = []
    candidates = [
        item for item in changed_files
        if isinstance(item.get("filename"), str)
        and item["filename"].endswith(".py")
        and not _is_test_source_path(item["filename"])
    ][:12]
    for item in candidates:
        path = item["filename"]
        record: dict[str, Any] = {
            "path": path, "status": "unavailable", "source_url": item.get("blob_url"),
            "changed_file_status": item.get("status"), "context_role": "production_implementation",
        }
        try:
            payload = request_json(
                f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
                {"ref": ref_sha},
            )
            if not isinstance(payload, dict) or payload.get("encoding") != "base64":
                raise GitHubAPIError(f"implementation source response was not base64 content: {path}")
            if payload.get("size", 0) > 512 * 1024:
                record["status"] = "too_large"
                results.append(record)
                continue
            encoded = payload.get("content")
            if not isinstance(encoded, str):
                raise GitHubAPIError(f"implementation source response omitted content: {path}")
            source = base64.b64decode(encoded, validate=False).decode("utf-8", errors="replace")
            analysis = extract_python_symbol_contexts(path, source, seeds)
            record.update({
                "status": analysis.get("status"),
                "source_url": payload.get("html_url") or record["source_url"],
                "symbols": redact_context_excerpts(analysis.get("symbols", [])),
                "symbols_truncated": analysis.get("symbols_truncated", False),
                "requested_symbols": analysis.get("requested_symbols", seeds),
                "execution": "not_executed",
            })
        except (GitHubAPIError, ValueError, UnicodeError) as exc:
            record["status"] = "failed"
            record["error"] = redact_sensitive_text(str(exc))
        results.append(record)
    return results


def fetch_test_candidates(
    full_name: str, token: str, ref_sha: str, changed_files: list[dict[str, Any]],
    log_excerpts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve exact pytest node IDs and convention-based tests against the failed commit tree."""
    payload = request_json(
        f"/repos/{full_name}/git/trees/{quote(ref_sha, safe='')}", token,
        {"recursive": 1},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list):
        raise GitHubAPIError("repository tree response is missing its tree array")
    tree_blobs = {
        item["path"]: item for item in payload["tree"]
        if isinstance(item, dict) and item.get("type") == "blob" and isinstance(item.get("path"), str)
    }
    tree_paths = list(tree_blobs)
    python_tests = [
        path for path in tree_paths
        if path.endswith(".py") and (
            PurePosixPath(path).name.startswith("test_")
            or PurePosixPath(path).name.endswith("_test.py")
        )
    ]
    matches: list[dict[str, Any]] = []
    exact_failures = []
    source_cache: dict[str, str | None] = {}
    for failure in extract_failed_test_nodeids(log_excerpts or []):
        source: str | None = None
        path = failure["test_file"]
        if path not in tree_blobs and failure.get("framework") == "unittest":
            basename_matches = [candidate for candidate in python_tests
                                if PurePosixPath(candidate).name == PurePosixPath(path).name]
            if len(basename_matches) == 1:
                path = basename_matches[0]
                failure["test_file"] = path
                failure["nodeid"] = f"{path}::{failure['test_id']}"
            elif len(basename_matches) > 1:
                status = "unresolved_ambiguous_test_module_path"
                exact_failures.append({**failure, "status": status, "_source_text": source if status == "verified_in_failed_commit_source" else None})
                continue
        if path not in tree_blobs:
            status = "unresolved_tree_truncated" if payload.get("truncated") else "not_present_in_failed_commit_tree"
        else:
            if path not in source_cache:
                try:
                    source_payload = request_json(
                        f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
                        {"ref": ref_sha},
                    )
                    encoded = source_payload.get("content") if isinstance(source_payload, dict) else None
                    if (not isinstance(source_payload, dict) or source_payload.get("encoding") != "base64"
                            or not isinstance(encoded, str) or source_payload.get("size", 0) > 512 * 1024):
                        source_cache[path] = None
                    else:
                        source_cache[path] = base64.b64decode(encoded, validate=False).decode("utf-8", errors="replace")
                except (GitHubAPIError, ValueError, UnicodeError):
                    source_cache[path] = None
            source = source_cache[path]
            if source is None:
                status = "unresolved_source_unavailable"
            else:
                try:
                    exists = _pytest_nodeid_exists(source, failure["test_id"])
                    status = "verified_in_failed_commit_source" if exists else "test_not_found_in_failed_commit_source"
                except ValueError:
                    status = "unresolved_source_parse_error"
        exact_failures.append({**failure, "status": status, "_source_text": source if status == "verified_in_failed_commit_source" else None})
    for changed in changed_files:
        source_path = changed.get("filename")
        if not isinstance(source_path, str) or not source_path.endswith(".py"):
            continue
        source = PurePosixPath(source_path)
        stem = source.stem
        expected_names = {f"test_{stem}.py", f"{stem}_test.py"}
        mirrored_parent_variants = {source.parent.parts}
        if source.parent.parts and source.parent.parts[0] in {"src", "lib", "app"}:
            mirrored_parent_variants.add(source.parent.parts[1:])
        for candidate in python_tests:
            test_path = PurePosixPath(candidate)
            if test_path.name not in expected_names:
                continue
            relative_test_parts = test_path.parts[1:] if test_path.parts and test_path.parts[0] in {"tests", "test"} else test_path.parts
            if test_path.name in expected_names and (
                not source.parent.parts or tuple(relative_test_parts[:-1]) in mirrored_parent_variants
                or len(relative_test_parts) == 1
            ):
                matches.append({
                    "source_file": source_path,
                    "test_file": candidate,
                    "match_basis": "module_filename_convention",
                })
    unique = {(item["source_file"], item["test_file"]): item for item in matches}
    return {
        "status": "partial_tree" if payload.get("truncated") else "complete",
        "tree_truncated": bool(payload.get("truncated")),
        "python_test_file_count": len(python_tests),
        "matches": list(unique.values())[:100],
        "matches_truncated": len(unique) > 100,
        "failed_tests": exact_failures,
        "failed_tests_status": "verified" if any(
            item["status"] == "verified_in_failed_commit_source" for item in exact_failures
        ) else "unresolved" if any(item["status"].startswith("unresolved_") for item in exact_failures) else
        "not_verified" if exact_failures else "not_found_in_logs",
        "execution": "not_executed",
    }


def fetch_previous_successful_run(
    full_name: str, token: str, failed_run: dict[str, Any],
) -> dict[str, Any] | None:
    workflow_id = failed_run.get("workflow_id")
    branch = failed_run.get("head_branch")
    failed_created = parse_time(failed_run.get("created_at"), utc_now())
    if not workflow_id:
        return None
    payload = request_json(
        f"/repos/{full_name}/actions/workflows/{workflow_id}/runs", token,
        {"branch": branch, "status": "success", "per_page": PAGE_SIZE},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise GitHubAPIError("previous successful workflow runs response is missing workflow_runs array")
    candidates = [
        run for run in payload["workflow_runs"] if isinstance(run, dict)
        and run.get("conclusion") == "success"
        and run.get("id") != failed_run.get("id")
        and parse_time(run.get("created_at"), failed_created) < failed_created
    ]
    if not candidates:
        return None
    previous = max(candidates, key=lambda run: parse_time(run.get("created_at"), failed_created))
    return {
        "run_id": previous.get("id"), "created_at": previous.get("created_at"),
        "head_sha": previous.get("head_sha"), "head_branch": previous.get("head_branch"),
        "url": previous.get("html_url"), "conclusion": previous.get("conclusion"),
    }


def fetch_commit_comparison(
    full_name: str, token: str, base_sha: str, head_sha: str,
) -> dict[str, Any]:
    """Fetch a bounded, source-linked diff between the prior success and failed run."""
    if not base_sha or not head_sha:
        raise GitHubAPIError("commit comparison requires both base and head SHAs")
    files: list[dict[str, Any]] = []
    comparison: dict[str, Any] | None = None
    files_status = "complete"
    for page in range(1, 4):
        payload = request_json(
            f"/repos/{full_name}/compare/{base_sha}...{head_sha}", token,
            {"per_page": PAGE_SIZE, "page": page},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
            raise GitHubAPIError("commit comparison response is missing its files array")
        if comparison is None:
            comparison = payload
        page_files = [item for item in payload["files"] if isinstance(item, dict)]
        for item in page_files:
            patch = item.get("patch")
            patch_status = "available" if isinstance(patch, str) else "not_provided"
            if isinstance(patch, str):
                patch = redact_sensitive_text(patch[:3000])
                if len(item["patch"]) > 3000:
                    patch += "\n[patch excerpt truncated]"
            files.append({
                "filename": redact_sensitive_text(str(item.get("filename") or "")),
                "status": item.get("status"),
                "additions": item.get("additions", 0),
                "deletions": item.get("deletions", 0),
                "changes": item.get("changes", 0),
                "blob_url": item.get("blob_url"),
                "raw_url": item.get("raw_url"),
                "patch": patch if isinstance(patch, str) else None,
                "patch_status": patch_status,
            })
        if len(page_files) < PAGE_SIZE:
            break
        if page == 3:
            files_status = "partial_page_limit"
    assert comparison is not None
    commit_candidates = []
    raw_commits = [item for item in (comparison.get("commits") or []) if isinstance(item, dict)]
    for item in raw_commits[:20]:
        sha = item.get("sha")
        if not isinstance(sha, str) or not sha:
            continue
        commit_record = {
            "sha": sha, "url": item.get("html_url"),
            "message": (item.get("commit") or {}).get("message"),
            "author_date": ((item.get("commit") or {}).get("author") or {}).get("date"),
            "files": [], "files_status": "unavailable",
        }
        try:
            detail = request_json(f"/repos/{full_name}/commits/{quote(sha, safe='')}", token)
            if isinstance(detail, dict) and isinstance(detail.get("files"), list):
                commit_record["files"] = [
                    {
                        "filename": file.get("filename"), "status": file.get("status"),
                        "patch": (redact_sensitive_text(file["patch"][:12000])
                                  if isinstance(file.get("patch"), str) else None),
                        "patch_status": "available" if isinstance(file.get("patch"), str) else "not_provided",
                    }
                    for file in detail["files"] if isinstance(file, dict) and isinstance(file.get("filename"), str)
                ]
                commit_record["files_status"] = "complete"
        except GitHubAPIError as exc:
            commit_record["files_error"] = str(exc)
            commit_record["files_status"] = "failed"
        commit_candidates.append(commit_record)
    return {
        "status": comparison.get("status"),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "url": comparison.get("html_url"),
        "ahead_by": comparison.get("ahead_by"),
        "behind_by": comparison.get("behind_by"),
        "total_commits": comparison.get("total_commits"),
        "files_status": files_status,
        "files": files,
        "commits": commit_candidates,
        "commits_status": "complete" if len(raw_commits) <= 20 else "partial_page_limit",
        "commit_file_details_status": (
            "unavailable" if not commit_candidates else
            "partial" if any(item.get("files_status") != "complete" for item in commit_candidates)
            or len(raw_commits) > 20 else "complete"
        ),
    }


def build_ci_incident(full_name: str, token: str, run: dict[str, Any]) -> dict[str, Any]:
    """Build a source-linked incident record; evidence retrieval failures remain explicit."""
    run_id = run.get("id")
    raw_attempt = run.get("run_attempt")
    attempt = raw_attempt if type(raw_attempt) is int and raw_attempt > 0 else None
    incident: dict[str, Any] = {
        "run_id": run_id, "run_attempt": attempt, "workflow_id": run.get("workflow_id"),
        "workflow": (run.get("workflow") or {}).get("name") or run.get("name"),
        "conclusion": run.get("conclusion"), "branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"), "created_at": run.get("created_at"),
        "run_url": run.get("html_url"), "failed_jobs": [], "log_excerpts": [],
        "previous_successful_run": None, "evidence_errors": [],
        "runtime_evidence": {"status": "not_attempted", "failed_tests": []},
    }
    try:
        if attempt is None:
            raise GitHubAPIError("workflow run attempt unavailable; cannot attribute job evidence to original failure")
        jobs = fetch_workflow_jobs(full_name, int(run_id), token, run_attempt=attempt)
        incident["failed_jobs"] = [
            {
                "job_id": job.get("id"), "name": job.get("name"), "run_attempt": attempt,
                "conclusion": job.get("conclusion"), "url": job.get("html_url"),
                "failed_steps": [
                    {"name": step.get("name"), "number": step.get("number"),
                     "conclusion": step.get("conclusion"), "started_at": step.get("started_at"),
                     "completed_at": step.get("completed_at")}
                    for step in job.get("steps", []) if isinstance(step, dict)
                    and step.get("conclusion") in FAILURE_CONCLUSIONS
                ],
            }
            for job in jobs if job.get("conclusion") in FAILURE_CONCLUSIONS
        ]
        incident["jobs_status"] = "retrieved"
        logs_failed = False
        runtime_artifact_provenance: dict[int, dict[str, Any]] = {}
        ambiguous_artifact_ids: set[int] = set()
        for job in jobs:
            if job.get("conclusion") not in FAILURE_CONCLUSIONS or not job.get("id"):
                continue
            try:
                archive = request_bytes(f"/repos/{full_name}/actions/jobs/{job['id']}/logs", token)
                incident["log_excerpts"].extend(extract_failed_log_excerpts(archive, [job]))
                for artifact_id, provenance in _artifact_provenance_from_job_log(archive, full_name, job).items():
                    if artifact_id in runtime_artifact_provenance:
                        ambiguous_artifact_ids.add(artifact_id)
                    runtime_artifact_provenance[artifact_id] = provenance
            except GitHubAPIError as exc:
                logs_failed = True
                incident["evidence_errors"].append(f"logs for job {job.get('name')}: {exc}")
        available_logs = any(item.get("status") == "available" for item in incident["log_excerpts"])
        truncated_logs = any(item.get("status") == "truncated" for item in incident["log_excerpts"])
        incident["logs_status"] = "retrieved" if available_logs and not truncated_logs and not logs_failed else (
            "partial" if available_logs else "truncated" if truncated_logs else "unavailable"
        )
        failed_nodeids = {
            item["nodeid"] for item in extract_failed_test_nodeids(incident["log_excerpts"])
            if isinstance(item.get("nodeid"), str)
        }
        for artifact_id in ambiguous_artifact_ids:
            runtime_artifact_provenance.pop(artifact_id, None)
        try:
            incident["runtime_evidence"] = fetch_tracer_tree_runtime_evidence(
                full_name, token, run, failed_nodeids,
                artifact_provenance=runtime_artifact_provenance,
            )
        except (GitHubAPIError, TypeError, ValueError, OSError, RuntimeError) as exc:
            # Runtime artifacts are optional. Their unavailability must not
            # block the existing static investigation or watcher checkpoint.
            incident["runtime_evidence"] = {
                "status": "unavailable",
                "error": str(exc),
                "failed_tests": [],
            }
    except (GitHubAPIError, ValueError, TypeError) as exc:
        incident["jobs_status"] = "failed"
        incident["logs_status"] = "not_attempted"
        incident["evidence_errors"].append(f"failed job details: {exc}")
    incident["commit_comparison"] = None
    incident["commit_comparison_status"] = "not_attempted"
    incident["comparison_basis"] = "unavailable"
    incident["pull_request_context"] = None
    incident["pull_request_context_status"] = "not_attempted"
    incident["source_contexts"] = []
    incident["source_context_status"] = "not_attempted"
    incident["test_candidates"] = None
    incident["test_candidate_status"] = "not_attempted"
    incident["implementation_contexts"] = []
    incident["implementation_context_status"] = "not_attempted"
    try:
        incident["previous_successful_run"] = fetch_previous_successful_run(full_name, token, run)
        incident["comparison_status"] = "matched" if incident["previous_successful_run"] else "no_prior_successful_run_found"
        previous = incident["previous_successful_run"]
        comparison_base_sha = None
        if previous and previous.get("head_sha"):
            comparison_base_sha = str(previous["head_sha"])
            incident["comparison_basis"] = "previous_successful_run"
        elif incident.get("head_sha"):
            try:
                incident["pull_request_context"] = fetch_pull_request_base_for_commit(
                    full_name, token, str(incident["head_sha"]), run.get("head_branch"),
                )
                if incident["pull_request_context"]:
                    incident["pull_request_context_status"] = "retrieved"
                    comparison_base_sha = incident["pull_request_context"].get("base_sha")
                    incident["comparison_basis"] = "pull_request_base_at_collection_time"
                else:
                    incident["pull_request_context_status"] = "not_found"
            except GitHubAPIError as exc:
                incident["pull_request_context_status"] = "failed"
                incident["evidence_errors"].append(f"associated pull request lookup: {exc}")
        else:
            incident["pull_request_context_status"] = "unavailable_missing_failed_sha"

        if comparison_base_sha and incident.get("head_sha"):
            try:
                incident["commit_comparison"] = fetch_commit_comparison(
                    full_name, token, comparison_base_sha, str(incident["head_sha"]),
                )
                incident["commit_comparison_status"] = incident["commit_comparison"]["files_status"]
            except GitHubAPIError as exc:
                incident["commit_comparison_status"] = "failed"
                label = "commit diff since previous success" if previous else "commit diff against pull-request base"
                incident["evidence_errors"].append(f"{label}: {exc}")
        else:
            incident["commit_comparison_status"] = "unavailable_no_comparison_base"

        changed_files = (incident.get("commit_comparison") or {}).get("files", [])
        if incident.get("head_sha") and (changed_files or incident.get("log_excerpts")):
            try:
                incident["test_candidates"] = fetch_test_candidates(
                    full_name, token, str(incident["head_sha"]), changed_files,
                    incident.get("log_excerpts", []),
                )
                incident["test_candidate_status"] = incident["test_candidates"]["status"]
            except GitHubAPIError as exc:
                incident["test_candidate_status"] = "failed"
                incident["evidence_errors"].append(f"test candidate discovery: {exc}")
        else:
            incident["test_candidate_status"] = "unavailable_no_changed_files_or_failed_sha"

        if incident.get("head_sha") and incident.get("log_excerpts"):
            try:
                incident["source_contexts"] = fetch_source_contexts(
                    full_name, token, str(incident["head_sha"]), incident["log_excerpts"],
                )
                incident["source_context_status"] = (
                    "retrieved" if incident["source_contexts"] else "no_source_references_found"
                )
            except GitHubAPIError as exc:
                incident["source_context_status"] = "failed"
                incident["evidence_errors"].append(f"source context at failed commit: {exc}")
        else:
            incident["source_context_status"] = "no_log_excerpts_or_failed_sha"

        if incident.get("head_sha") and changed_files:
            try:
                incident["implementation_contexts"] = fetch_implementation_contexts(
                    full_name, token, str(incident["head_sha"]), changed_files,
                    incident["source_contexts"],
                )
                implementation_symbols = sum(
                    len(item.get("symbols", [])) for item in incident["implementation_contexts"]
                )
                incident["implementation_context_status"] = (
                    "retrieved" if implementation_symbols else "no_matching_symbols"
                )
            except GitHubAPIError as exc:
                incident["implementation_context_status"] = "failed"
                incident["evidence_errors"].append(f"production implementation context: {exc}")
        else:
            incident["implementation_context_status"] = "unavailable_no_changed_files_or_failed_sha"

        comparison = incident.get("commit_comparison") or {}
        commits = comparison.get("commits") or []
        for commit in commits:
            if commit.get("files_status") == "failed":
                incident["evidence_errors"].append(
                    f"changed files for commit {commit.get('sha')}: {commit.get('files_error', 'unavailable')}"
                )
        if commits:
            failed_test_records = (incident.get("test_candidates") or {}).get("failed_tests", [])
            discovered_test_paths = {
                item.get("test_file") for item in failed_test_records
                if isinstance(item.get("test_file"), str)
            }
            discovered_test_paths.update(
                item.get("test_file") for item in (incident.get("test_candidates") or {}).get("matches", [])
                if isinstance(item.get("test_file"), str)
            )
            failing_source_paths = {
                item.get("path") for item in incident.get("source_contexts", [])
                if isinstance(item.get("path"), str) and item.get("path") not in discovered_test_paths
            }
            failing_source_symbols: dict[str, set[str]] = {}
            failing_source_symbol_lines: dict[str, dict[str, set[int]]] = {}
            test_source_traces: list[dict[str, Any]] = []
            changed_python_paths = sorted({
                file.get("filename") for commit in commits for file in commit.get("files", [])
                if isinstance(file.get("filename"), str) and file["filename"].endswith(".py")
                and file.get("filename") not in discovered_test_paths
                and not PurePosixPath(file.get("filename")).name.startswith("test_")
                and not PurePosixPath(file.get("filename")).name.endswith("_test.py")
            })[:20]
            implementation_source_cache: dict[str, str | None] = {}
            for failed_test in failed_test_records:
                test_source = failed_test.get("_source_text")
                if not isinstance(test_source, str):
                    test_source_traces.append({"nodeid": failed_test.get("nodeid"), "status": "test_source_unavailable"})
                    continue
                for implementation_path in changed_python_paths:
                    if implementation_path not in implementation_source_cache:
                        try:
                            source_payload = request_json(
                                f"/repos/{full_name}/contents/{quote(implementation_path, safe='/')}", token,
                                {"ref": incident.get("head_sha")},
                            )
                            encoded = source_payload.get("content") if isinstance(source_payload, dict) else None
                            if (not isinstance(source_payload, dict) or source_payload.get("encoding") != "base64"
                                    or not isinstance(encoded, str) or source_payload.get("size", 0) > 512 * 1024):
                                implementation_source_cache[implementation_path] = None
                            else:
                                implementation_source_cache[implementation_path] = base64.b64decode(
                                    encoded, validate=False,
                                ).decode("utf-8", errors="replace")
                        except (GitHubAPIError, ValueError, UnicodeError) as exc:
                            implementation_source_cache[implementation_path] = None
                            incident["evidence_errors"].append(
                                f"test-to-source context {implementation_path}: {exc}"
                            )
                    implementation_source = implementation_source_cache[implementation_path]
                    if not isinstance(implementation_source, str):
                        continue
                    matching_failure_lines = [
                        item.get("line") for item in incident.get("source_contexts", [])
                        if item.get("path") == implementation_path and isinstance(item.get("line"), int)
                    ]
                    trace = trace_test_to_source(
                        test_source, failed_test.get("test_id", "").split("::")[-1].split("[")[0],
                        implementation_source, PurePosixPath(implementation_path).stem,
                        failure_line=matching_failure_lines[0] if matching_failure_lines else None,
                    )
                    test_source_traces.append({
                        "nodeid": failed_test.get("nodeid"),
                        "implementation_path": implementation_path,
                        "status": trace.get("status"),
                        "asserted_fields": trace.get("asserted_fields", []),
                        "entrypoints": trace.get("entrypoints", []),
                        "output_functions": trace.get("output_functions", []),
                        "source_symbols": trace.get("source_symbols", []),
                        "source_symbol_lines": trace.get("source_symbol_lines", {}),
                        "selected_dispatch_branch": trace.get("selected_dispatch_branch"),
                        "input_shape_hints": trace.get("input_shape_hints", []),
                        "asserted_names": trace.get("asserted_names", []),
                        "monkeypatched_targets": trace.get("monkeypatched_targets", []),
                        "observed_calls": trace.get("observed_calls", []),
                        "unmatched_monkeypatch_targets": trace.get("unmatched_monkeypatch_targets", []),
                        "failure_site": trace.get("failure_site"),
                        "basis": trace.get("basis"),
                    })
                    if trace.get("status") == "traced" and trace.get("source_symbols"):
                        failing_source_symbols.setdefault(implementation_path, set()).update(
                            trace["source_symbols"]
                        )
                        line_map = trace.get("source_symbol_lines", {})
                        for symbol, line_numbers in line_map.items():
                            failing_source_symbol_lines.setdefault(implementation_path, {}).setdefault(
                                symbol, set(),
                            ).update(line_numbers)
            incident["test_source_traces"] = test_source_traces
            for trace in test_source_traces:
                implementation_path = trace.get("implementation_path")
                if trace.get("status") == "traced" and isinstance(implementation_path, str):
                    failing_source_paths.add(implementation_path)
            for failed_test in failed_test_records:
                failed_test.pop("_source_text", None)
            for source_context in incident.get("source_contexts", []):
                path = source_context.get("path")
                if path in discovered_test_paths:
                    continue
                analysis = source_context.get("source_analysis") or {}
                scopes = analysis.get("scope", []) if isinstance(analysis, dict) else []
                names = {
                    item.get("name") for item in scopes
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                }
                if isinstance(path, str) and names:
                    failing_source_symbols.setdefault(path, set()).update(names)
            # Resolve changed Python symbols only for files already implicated by
            # the failed source context. This keeps the additional API work bounded.
            for commit in commits:
                for changed_file in commit.get("files", []):
                    path = changed_file.get("filename")
                    patch = changed_file.get("patch")
                    if path not in failing_source_paths or not path.endswith(".py") or not isinstance(patch, str):
                        continue
                    try:
                        source_payload = request_json(
                            f"/repos/{full_name}/contents/{quote(path, safe='/')}", token,
                            {"ref": commit.get("sha")},
                        )
                        encoded = source_payload.get("content") if isinstance(source_payload, dict) else None
                        if (not isinstance(source_payload, dict) or source_payload.get("encoding") != "base64"
                                or not isinstance(encoded, str) or source_payload.get("size", 0) > 512 * 1024):
                            changed_file["symbol_analysis_status"] = "source_unavailable"
                            continue
                        commit_source = base64.b64decode(encoded, validate=False).decode("utf-8", errors="replace")
                        symbol_result = changed_python_symbols(commit_source, patch)
                        changed_file["changed_symbols"] = symbol_result.get("changed_symbols", [])
                        changed_file["changed_lines"] = symbol_result.get("changed_lines", [])
                        changed_file["symbol_analysis_status"] = symbol_result.get("status")
                    except (GitHubAPIError, ValueError, UnicodeError) as exc:
                        changed_file["symbol_analysis_status"] = "failed"
                        changed_file["symbol_analysis_error"] = str(exc)
            candidates = (incident.get("test_candidates") or {}).get("matches", [])
            failing_test_paths = {
                item.get("test_file") for item in candidates
                if isinstance(item.get("test_file"), str)
            }
            for failure in (incident.get("test_candidates") or {}).get("failed_tests", []):
                if isinstance(failure.get("test_file"), str):
                    failing_test_paths.add(failure["test_file"])
            incident["regression_attribution"] = rank_regression_candidates(
                commits, failing_source_paths=failing_source_paths,
                failing_test_paths=failing_test_paths,
                failing_source_symbols=failing_source_symbols,
                failing_source_symbol_lines=failing_source_symbol_lines,
            )
        else:
            incident["regression_attribution"] = {
                "status": "insufficient_commit_history",
                "method": "changed-file overlap with failure source/test paths",
                "causality": "not_assessed", "candidate_count": 0, "candidates": [],
                "limitations": ["No commit-level candidate metadata was available in the comparison window."],
            }
    except GitHubAPIError as exc:
        incident["comparison_status"] = "failed"
        incident["commit_comparison_status"] = "not_attempted"
        incident["evidence_errors"].append(f"previous successful run comparison: {exc}")
    incident["failure_diagnosis"] = diagnose_ci_failure(incident.get("log_excerpts", []))
    failure_context = None
    try:
        failure_context = collect_failed_investigation(
            full_name, token, run, incident, request_json, request_bytes, redact_sensitive_text)
        incident["failed_investigation_plan"] = failure_context[0]
    except (GitHubAPIError, ValueError, TypeError, KeyError, OSError) as exc:
        incident["failed_investigation_plan"] = {
            "status": "planning_unavailable", "execution": "not_executed",
            "reason": redact_sensitive_text(str(exc))}
    try:
        incident["replay_plan"] = select_replay(
            full_name, token, run, incident, request_json, fetch_workflow_jobs,
            request_bytes, redact_sensitive_text, failure_context=failure_context,
        )
    except (GitHubAPIError, ValueError, TypeError, KeyError, OSError) as exc:
        incident["replay_plan"] = {"status": "planning_unavailable", "execution": "not_executed",
                                   "reason": redact_sensitive_text(str(exc))}
    incident["findings"] = build_incident_findings(
        full_name, incident, collected_at=utc_now().isoformat(),
    )
    return incident


def collection(path: str, token: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    query = dict(params or {})
    query.setdefault("per_page", PAGE_SIZE)
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        query["page"] = page
        payload = request_json(path, token, query)
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise GitHubAPIError(f"Expected an array of objects ({path}, page {page})")
        items.extend(payload)
        if len(payload) < PAGE_SIZE:
            return items
        page += 1


def discover_repositories(owner: str, token: str) -> tuple[list[dict[str, Any]], str]:
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    try:
        identity = request_json("/user", token)
    except GitHubAPIError:
        identity = {}
    if isinstance(identity, dict) and identity.get("login", "").casefold() == owner.casefold():
        path = "/user/repos"
        params = {"affiliation": "owner", "sort": "updated"}
        discovery_scope = "authenticated_owner_public_only"
    else:
        path = f"/users/{owner}/repos"
        params = {"type": "owner", "sort": "updated"}
        discovery_scope = "public_owner_fallback"
    repositories = collection(path, token, params)
    owned = [
        repo for repo in repositories
        if (repo.get("owner") or {}).get("login", "").casefold() == owner.casefold()
        and not repo.get("archived", False)
        and not repo.get("private", False)
    ]
    return owned, discovery_scope



def select_repositories(
    owner: str, token: str, selected: list[str], *, allow_private: bool = False,
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Resolve only explicitly selected repositories; inaccessible targets are reported."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    repositories: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw_name in selected:
        name = raw_name.strip()
        if not name:
            continue
        full_name = name if "/" in name else f"{owner}/{name}"
        parts = full_name.split("/")
        if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
            errors.append(f"Invalid repository selection: {name!r}")
            continue
        if parts[0].casefold() != owner.casefold():
            errors.append("A repository selection outside the configured owner was rejected.")
            continue
        if full_name.casefold() in seen:
            continue
        seen.add(full_name.casefold())
        try:
            repo = request_json(f"/repos/{full_name}", token)
        except GitHubAPIError:
            # A 404 may mean a private repository hidden from this token. Do not
            # echo the selected name or API path into a public workflow report.
            errors.append("A selected repository was inaccessible or unauthorized; selection skipped.")
            continue
        if not isinstance(repo, dict) or repo.get("full_name", "").casefold() != full_name.casefold():
            errors.append("GitHub returned an unexpected repository record; selection skipped.")
            continue
        if repo.get("private", False) and not allow_private:
            # Public workflow/default remains private-safe; local scans require explicit opt-in.
            errors.append("A private repository selection was skipped; use --include-private only for local, non-published reports.")
            continue
        if repo.get("archived", False):
            errors.append(f"{full_name}: archived repository skipped")
            continue
        repositories.append(repo)
    return repositories, "explicit_allowlist", errors


def fetch_workflow_runs(full_name: str, token: str, since: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    """Page Actions runs until the scan window is covered, not merely the newest 100."""
    runs: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_count: int | None = None
    max_pages = 100
    for page in range(1, max_pages + 1):
        payload = request_json(
            f"/repos/{full_name}/actions/runs", token,
            {"per_page": PAGE_SIZE, "page": page},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise GitHubAPIError("workflow runs response is missing workflow_runs array")
        if total_count is None and isinstance(payload.get("total_count"), int):
            total_count = payload["total_count"]
        page_runs = [item for item in payload["workflow_runs"] if isinstance(item, dict)]
        runs.extend(page_runs)
        if len(page_runs) < PAGE_SIZE:
            break
        oldest = min((parse_time(item.get("updated_at"), utc_now()) for item in page_runs), default=utc_now())
        if oldest < since:
            break
    else:
        warnings.append(f"workflow run pagination reached the {max_pages}-page safety limit")
    if total_count is not None and total_count > len(runs) and not warnings:
        oldest = min((parse_time(item.get("updated_at"), utc_now()) for item in runs), default=utc_now())
        if oldest >= since:
            warnings.append(f"only {len(runs)} of {total_count} workflow runs were retrieved; scan window may be incomplete")
    return runs, warnings

def event_key(kind: str, item_id: Any, updated_at: str | None) -> str:
    return f"{kind}:{item_id}:{updated_at or 'unknown'}"


def record_event(
    events: list[dict[str, Any]], seen: dict[str, str], repo: str, kind: str,
    item_id: Any, updated_at: str | None, occurred_at: str | None, url: str | None,
    summary: dict[str, Any], *, mark_seen: bool = True,
) -> None:
    key = f"{repo}:{event_key(kind, item_id, updated_at)}"
    if key in seen:
        return
    if mark_seen:
        seen[key] = utc_now().isoformat()
    events.append({
        "repository": repo,
        "kind": kind,
        "id": item_id,
        "updated_at": updated_at,
        "occurred_at": occurred_at or updated_at,
        "url": url,
        "summary": summary,
    })


def record_review_observation(
    events: list[dict[str, Any]], seen: dict[str, str], observations: dict[str, Any],
    repo: str, number: int, review: dict[str, Any], pull: dict[str, Any], now: datetime,
) -> None:
    """Record an observed review transition separately from its original submission."""
    review_id = review.get("id")
    submitted_at = review.get("submitted_at")
    state = review.get("state")
    summary = {
        "pull_request": number, "state": state,
        "author": compact_user(review.get("user")), "body": review.get("body") or "",
    }
    url = review.get("html_url") or pull.get("html_url")
    if (not isinstance(review_id, int) or isinstance(review_id, bool)
            or not isinstance(submitted_at, str) or not submitted_at
            or not isinstance(state, str) or not state):
        # No reliable review identity/revision; preserve existing collection behavior.
        record_event(events, seen, repo, "pull_request_review", review_id,
                     submitted_at, submitted_at, url, summary)
        return
    key = f"{number}:{review_id}"
    prior = observations.get(key)
    observed_at = now.isoformat()
    if (isinstance(prior, dict) and prior.get("submitted_at") == submitted_at
            and isinstance(prior.get("state"), str) and prior.get("state")):
        if prior["state"] != state:
            summary.update({
                "previous_state": prior["state"],
                "submitted_at": submitted_at,
                "state_observed_at": observed_at,
                "timestamp_basis": "state_observation",
            })
            # The API does not provide the transition instant. Do not substitute
            # submission time or claim that the scan timestamp is occurrence time.
            events.append({
                "repository": repo, "kind": "pull_request_review", "id": review_id,
                "updated_at": observed_at, "occurred_at": None,
                "url": url, "summary": summary,
            })
    else:
        # A legacy timestamp marker cannot prove what state was observed before.
        # Seed the currently returned state without replaying a known submission.
        record_event(events, seen, repo, "pull_request_review", review_id,
                     submitted_at, submitted_at, url, summary)
    observations[key] = {"submitted_at": submitted_at, "state": state,
                         "last_observed_at": observed_at}
    # Retain the original dedup marker while this review is still observed.
    seen[f"{repo}:{event_key('pull_request_review', review_id, submitted_at)}"] = observed_at


def record_incident_artifact_index(
    state: dict[str, Any], events: list[dict[str, Any]], watcher_run_id: str,
    observed_at: datetime,
) -> None:
    """Index report artifacts by target workflow run without copying log content into state."""
    if not watcher_run_id.isdecimal():
        return
    index = state.setdefault("incident_index", {})
    if not isinstance(index, dict):
        index = {}
        state["incident_index"] = index
    for event in events:
        if event.get("kind") != "workflow_failure":
            continue
        repository = event.get("repository")
        incident = (event.get("summary") or {}).get("incident")
        run_id = incident.get("run_id") if isinstance(incident, dict) else None
        if not isinstance(repository, str) or not isinstance(run_id, (int, str)):
            continue
        key = f"{repository}#{run_id}"
        index[key] = {
            "repository": repository,
            "run_id": str(run_id),
            "watcher_run_id": watcher_run_id,
            "artifact_name": f"repository-activity-{watcher_run_id}",
            "observed_at": observed_at.isoformat(),
        }
    cutoff = observed_at - timedelta(days=30)
    retained = []
    for key, value in index.items():
        if not isinstance(value, dict) or not isinstance(value.get("observed_at"), str):
            continue
        if parse_time(value["observed_at"], datetime.min.replace(tzinfo=timezone.utc)) >= cutoff:
            retained.append((key, value))
    retained.sort(key=lambda item: item[1].get("observed_at", ""), reverse=True)
    state["incident_index"] = dict(retained[:2000])


def compact_user(value: Any) -> str | None:
    return value.get("login") if isinstance(value, dict) else None


def scan_repository(
    full_name: str, token: str, repo_state: dict[str, Any], lookback_hours: int,
) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    complete = True
    now = utc_now()
    previous = parse_time(repo_state.get("last_successful_scan"), now - timedelta(hours=lookback_hours))
    since = (previous - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    seen = repo_state.setdefault("seen", {})
    if not isinstance(seen, dict):
        seen = {}
        repo_state["seen"] = seen

    review_observations = repo_state.setdefault("review_observations", {})
    if not isinstance(review_observations, dict):
        review_observations = {}
        repo_state["review_observations"] = review_observations

    def attempt(label: str, operation):
        nonlocal complete
        try:
            return operation()
        except (GitHubAPIError, OSError, ValueError) as exc:
            complete = False
            errors.append(f"{label}: {exc}")
            return None

    issue_items = attempt(
        "issues and pull requests",
        lambda: collection(f"/repos/{full_name}/issues", token, {"state": "all", "since": since}),
    )
    if issue_items is not None:
        for item in issue_items:
            is_pr = isinstance(item.get("pull_request"), dict)
            kind = "pull_request" if is_pr else "issue"
            record_event(
                events, seen, full_name, kind, item.get("id"), item.get("updated_at"),
                item.get("created_at"), item.get("html_url"),
                {
                    "number": item.get("number"), "title": item.get("title"),
                    "state": item.get("state"), "author": compact_user(item.get("user")),
                    "labels": [label.get("name") for label in item.get("labels", []) if isinstance(label, dict)],
                },
            )
            if is_pr:
                number = item.get("number")
                if not isinstance(number, int):
                    continue
                pull = attempt(
                    f"pull request #{number}",
                    lambda number=number: request_json(f"/repos/{full_name}/pulls/{number}", token),
                )
                if isinstance(pull, dict):
                    reviews = attempt(
                        f"reviews for pull request #{number}",
                        lambda number=number: collection(f"/repos/{full_name}/pulls/{number}/reviews", token),
                    )
                    if reviews is not None:
                        versions: dict[int, set[tuple[str, str]]] = {}
                        for review in reviews:
                            rid, submitted, state = review.get("id"), review.get("submitted_at"), review.get("state")
                            if isinstance(rid, int) and isinstance(submitted, str) and isinstance(state, str):
                                versions.setdefault(rid, set()).add((submitted, state))
                        conflicting = {rid for rid, values in versions.items() if len(values) > 1}
                        if conflicting:
                            complete = False
                            errors.append(f"reviews for pull request #{number}: conflicting snapshots for {len(conflicting)} review(s); checkpoint withheld")
                        for review in reviews:
                            review_id = review.get("id")
                            if isinstance(review_id, int) and review_id in conflicting:
                                continue
                            record_review_observation(
                                events, seen, review_observations, full_name,
                                number, review, pull, now,
                            )

    issue_comments = attempt(
        "issue comments",
        lambda: collection(f"/repos/{full_name}/issues/comments", token, {"since": since}),
    )
    if issue_comments is not None:
        for comment in issue_comments:
            record_event(
                events, seen, full_name, "issue_comment", comment.get("id"), comment.get("updated_at"),
                comment.get("created_at"), comment.get("html_url"),
                {
                    "author": compact_user(comment.get("user")), "body": comment.get("body") or "",
                    "issue_url": comment.get("issue_url"),
                },
            )

    review_comments = attempt(
        "pull request review comments",
        lambda: collection(f"/repos/{full_name}/pulls/comments", token, {"since": since}),
    )
    if review_comments is not None:
        for comment in review_comments:
            record_event(
                events, seen, full_name, "pull_request_review_comment", comment.get("id"),
                comment.get("updated_at"), comment.get("created_at"), comment.get("html_url"),
                {
                    "author": compact_user(comment.get("user")), "body": comment.get("body") or "",
                    "path": comment.get("path"), "pull_request_url": comment.get("pull_request_url"),
                },
            )

    incident_evidence = repo_state.setdefault("incident_evidence", {})
    if not isinstance(incident_evidence, dict):
        incident_evidence = {}
        repo_state["incident_evidence"] = incident_evidence
    legacy_failure_keys = [
        key for key in seen
        if isinstance(key, str)
        and key.startswith(f"{full_name}:workflow_failure:")
        and key not in incident_evidence
    ]
    workflow_since = previous
    pending_replay_keys = [
        key for key, value in incident_evidence.items()
        if isinstance(value, dict) and value.get("replay_status") == "awaiting_later_success"
        and parse_time(value.get("updated_at"), now) >= now - timedelta(days=90)
    ]
    if pending_replay_keys:
        workflow_since = min([workflow_since, *[
            parse_time(incident_evidence[key].get("updated_at"), previous) - timedelta(minutes=5)
            for key in pending_replay_keys
        ]])
    if legacy_failure_keys:
        legacy_times = []
        for key in legacy_failure_keys:
            parts = key.split(":", 3)
            if len(parts) == 4:
                observed_at = parse_time(seen.get(key), previous)
                legacy_times.append(parse_time(parts[3], observed_at) - timedelta(minutes=5))
        if legacy_times:
            workflow_since = min([workflow_since, *legacy_times])
    try:
        runs, run_warnings = fetch_workflow_runs(full_name, token, workflow_since)
        warnings.extend(run_warnings)
    except GitHubAPIError as exc:
        if "HTTP 403" in str(exc) or "HTTP 404" in str(exc):
            complete = False
            errors.append(f"workflow runs are not accessible with this token; checkpoint withheld: {exc}")
            runs = []
        else:
            complete = False
            errors.append(f"workflow runs: {exc}")
            runs = []
    for run in runs:
        updated = parse_time(run.get("updated_at"), now)
        if updated < workflow_since or run.get("conclusion") not in FAILURE_CONCLUSIONS:
            continue
        failure_key = f"{full_name}:{event_key('workflow_failure', run.get('id'), run.get('updated_at'))}"
        evidence_state = incident_evidence.get(failure_key)
        if (isinstance(evidence_state, dict) and evidence_state.get("status") == "complete"
                and evidence_state.get("replay_status") != "awaiting_later_success"):
            continue
        # Legacy watcher state stored only a seen timestamp, not evidence completeness.
        # Revisit those failures once and replace the old dedup marker with an explicit status.
        incident = build_ci_incident(full_name, token, run)
        evidence_errors = incident.get("evidence_errors") or []
        replay_status = (incident.get("replay_plan") or {}).get("status")
        was_pending = isinstance(evidence_state, dict) and evidence_state.get("replay_status") == "awaiting_later_success"
        if was_pending and replay_status == "awaiting_later_success" and not evidence_errors:
            continue
        seen.pop(failure_key, None)
        incident_evidence[failure_key] = {
            "status": "pending" if evidence_errors else "complete",
            "updated_at": run.get("updated_at"),
            "replay_status": replay_status,
        }
        if evidence_errors:
            complete = False
            errors.append(
                f"workflow failure run {run.get('id')} has incomplete incident evidence; "
                "checkpoint withheld and evidence will be retried on the next scan"
            )
        record_event(
            events, seen, full_name, "workflow_failure", run.get("id"), run.get("updated_at"),
            run.get("created_at"), run.get("html_url"),
            {
                "name": run.get("name"), "workflow": (run.get("workflow") or {}).get("name"),
                "status": run.get("status"), "conclusion": run.get("conclusion"),
                "branch": run.get("head_branch"), "event": run.get("event"),
                "incident": incident,
            },
            mark_seen=not bool(evidence_errors),
        )

    if complete:
        repo_state["last_successful_scan"] = now.isoformat()
    cutoff_time = now - timedelta(days=90)
    cutoff = cutoff_time.isoformat()
    for key, timestamp in list(seen.items()):
        if not isinstance(timestamp, str) or timestamp < cutoff:
            del seen[key]
    for key, observation in list(review_observations.items()):
        timestamp = observation.get("last_observed_at") if isinstance(observation, dict) else None
        if not isinstance(timestamp, str) or parse_time(timestamp, datetime.min.replace(tzinfo=timezone.utc)) < cutoff_time:
            del review_observations[key]
    for key, evidence in list(incident_evidence.items()):
        updated_at = evidence.get("updated_at") if isinstance(evidence, dict) else None
        if not isinstance(updated_at, str) or parse_time(updated_at, now) < cutoff_time:
            del incident_evidence[key]
    return events, errors, warnings, complete


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Repository activity report", "",
        f"- Owner: `{report['owner']}`",
        f"- Generated: `{report['generated_at']}`",
        f"- Repositories discovered: {report['repository_count']}",
        f"- New events: {len(report['events'])}",
        f"- Repository discovery scope: `{report['discovery_scope']}`",
        f"- Repositories with incomplete scans: {len(report['errors'])}",
        f"- Collection warnings: {len(report['warnings'])}", "",
    ]
    lines.extend(["## Repositories scanned", ""])
    lines.extend(f"- `{name}`" for name in report["repositories"])
    lines.append("")
    if report["events"]:
        lines.extend(["## New activity", ""])
        for event in report["events"]:
            title = event["summary"].get("title") or event["summary"].get("name") or event["kind"]
            lines.extend([
                f"### `{event['repository']}` · {event['kind']} · {title}", "",
                f"- Updated: {event.get('updated_at') or 'unknown'}",
                f"- Source: {event.get('url') or 'URL unavailable'}",
            ])
            summary = event["summary"]
            for key in ("state", "conclusion", "author", "branch", "event", "path"):
                if summary.get(key) is not None:
                    lines.append(f"- {key.replace('_', ' ').title()}: {summary[key]}")
            if summary.get("timestamp_basis") == "state_observation":
                lines.append(f"- Previous state: {summary['previous_state']}")
                lines.append(f"- Review submission: {summary['submitted_at']}")
                lines.append(f"- State observed at: {summary['state_observed_at']} (transition time unknown)")
            incident = summary.get("incident")
            if isinstance(incident, dict):
                lines.extend(["", "#### CI incident evidence", "",
                              f"- Failed run: {incident.get('run_url') or 'URL unavailable'}",
                              f"- Jobs detail: {incident.get('jobs_status', 'unknown')}",
                              f"- Log collection: {incident.get('logs_status', 'unknown')}",
                              f"- Log excerpts: {len(incident.get('log_excerpts', []))}",
                              f"- Previous successful run: {(incident.get('previous_successful_run') or {}).get('url') or 'not found'}",
                              f"- Commit diff status: {incident.get('commit_comparison_status', 'not_attempted')}",
                              f"- Comparison basis: {incident.get('comparison_basis', 'unavailable')}",
                              f"- Associated pull request: {(incident.get('pull_request_context') or {}).get('url') or incident.get('pull_request_context_status', 'not_attempted')}"])
                commit_comparison = incident.get("commit_comparison")
                if isinstance(commit_comparison, dict):
                    lines.extend([f"- Commit comparison: {commit_comparison.get('url') or 'URL unavailable'}",
                                  f"- Changed files: {len(commit_comparison.get('files', []))}"])
                    for changed_file in commit_comparison.get("files", []):
                        lines.append(
                            f"  - `{changed_file.get('filename')}` ({changed_file.get('status')}; "
                            f"+{changed_file.get('additions', 0)}/-{changed_file.get('deletions', 0)})"
                        )
                        patch = changed_file.get("patch")
                        if patch:
                            lines.extend(["", "    ```diff", *[f"    {line}" for line in patch.splitlines()], "    ```"])
                        elif changed_file.get("patch_status") == "not_provided":
                            lines.append("    - Diff hunk not supplied by GitHub; use the file link above.")
                lines.append(f"- Test candidate discovery: {incident.get('test_candidate_status', 'not_attempted')}")
                test_candidates = incident.get("test_candidates")
                if isinstance(test_candidates, dict):
                    lines.append(f"- Python test files in repository tree: {test_candidates.get('python_test_file_count', 0)}")
                    for candidate in test_candidates.get("matches", []):
                        lines.append(f"  - `{candidate['source_file']}` → `{candidate['test_file']}` (filename convention only; not executed)")
                lines.append(f"- Source context: {incident.get('source_context_status', 'not_attempted')}")
                replay = incident.get("replay_plan") or {}
                lines.append("- Experimental replay plan: " + str(replay.get("status", "not_attempted")) + " (target code not executed)")
                if replay.get("repaired_run_id"):
                    lines.append("- Selected later successful run: " + str(replay["repaired_run_id"]))
                runtime_evidence = incident.get("runtime_evidence") or {}
                runtime_status = runtime_evidence.get("status", "not_attempted")
                lines.append("- Tracer Tree runtime evidence: " + str(runtime_status))
                for runtime_test in runtime_evidence.get("failed_tests", []):
                    runtime_calls = runtime_test.get("calls", [])
                    runtime_count = runtime_test.get("call_count", len(runtime_calls))
                    runtime_test_id = runtime_test.get("test_id")
                    lines.append("- Runtime observations for " + str(runtime_test_id) + ": " + str(runtime_count) + " function calls (execution association only; not causal proof)")
                    if runtime_test.get("tested_commit_sha"):
                        lines.append("  - Tested commit: " + str(runtime_test.get("tested_commit_sha")))
                    for runtime_call in runtime_calls[:15]:
                        lines.append("  - " + str(runtime_call.get("file")) + ":" + str(runtime_call.get("line")) + " " + str(runtime_call.get("function")))
                for trace in incident.get("test_source_traces", []):
                    lines.append(
                        f"- Test-to-source trace: `{trace.get('nodeid')}` → `{trace.get('implementation_path')}`; "
                        f"status `{trace.get('status')}`; asserted fields {trace.get('asserted_fields', [])}; "
                        f"monkeypatch targets {trace.get('monkeypatched_targets', [])}; "
                        f"unmatched targets {trace.get('unmatched_monkeypatch_targets', [])}; "
                        f"failure site {trace.get('failure_site')}"
                    )
                for source_context in incident.get("source_contexts", []):
                    lines.extend(["", f"**Source: `{source_context.get('path')}` line {source_context.get('line')}**"])
                    if source_context.get("source_url"):
                        lines.append(f"- File: {source_context['source_url']}")
                    if source_context.get("excerpt"):
                        lines.extend(["", "```text", source_context["excerpt"], "```"])
                    scope_contexts = source_context.get("scope_contexts") or {}
                    if isinstance(scope_contexts, dict):
                        lines.append(f"- Complete local scope evidence: {scope_contexts.get('status', 'unavailable')} (syntax only; not executed)")
                        for symbol in scope_contexts.get("symbols", []):
                            lines.extend(["", f"**{source_context.get('context_role', 'source')} scope: `{symbol.get('name')}` ({symbol.get('kind')}, lines {symbol.get('line')}-{symbol.get('end_line')})**", "", "```python", symbol.get("excerpt", ""), "```"])
                    fixture_contexts = source_context.get("fixture_contexts") or {}
                    if isinstance(fixture_contexts, dict) and fixture_contexts.get("status") not in {None, "unavailable"}:
                        lines.append(f"- Cross-file pytest fixture evidence: {source_context.get('fixture_context_status', fixture_contexts.get('status'))} (syntax only; not executed)")
                        for fixture in fixture_contexts.get("symbols", []):
                            if fixture.get("fixture_autouse"):
                                fixture_kind = "autouse fixture"
                            elif fixture.get("symbol_role") == "fixture":
                                fixture_kind = "requested/dependency fixture"
                            else:
                                fixture_kind = "fixture helper"
                            lines.extend(["", f"Pytest fixture: {fixture.get('fixture_name') or fixture.get('name')} from {fixture.get('path')} ({fixture_kind})"])
                            if fixture.get("source_url"):
                                lines.append(f"- Source: {fixture['source_url']}")
                            lines.extend(["", f"{chr(96) * 3}python", fixture.get("excerpt", ""), f"{chr(96) * 3}"])
                        if fixture_contexts.get("unresolved_fixtures"):
                            lines.append(f"- Fixture references not resolved in inspected test/conftest sources: {', '.join(fixture_contexts['unresolved_fixtures'])}")
                    analysis = source_context.get("source_analysis")
                    if isinstance(analysis, dict):
                        lines.append(f"- Python source analysis: {analysis.get('status')} (syntax only; not executed)")
                        for scope in analysis.get("scope", []):
                            lines.append(f"  - Enclosing {scope['kind']}: `{scope['name']}` (lines {scope['line']}-{scope['end_line']})")
                        if analysis.get("imports"):
                            imported = [item.get("module", "") + (f".{item['name']}" if item.get("name") else "")
                                        for item in analysis["imports"]]
                            lines.append(f"  - Imports: {', '.join(imported)}")
                        if analysis.get("calls_in_innermost_scope"):
                            called = sorted({item["name"] for item in analysis["calls_in_innermost_scope"]})
                            lines.append(f"  - Calls in innermost scope: {', '.join(called)}")
                        if analysis.get("syntax_error"):
                            error = analysis["syntax_error"]
                            lines.append(f"  - Syntax error: {error['message']} (line {error['line']})")
                lines.append(f"- Production implementation context: {incident.get('implementation_context_status', 'not_attempted')} (syntax only; not executed)")
                for implementation in incident.get("implementation_contexts", []):
                    lines.extend(["", f"**Production implementation: `{implementation.get('path')}` ({implementation.get('status')})**"])
                    if implementation.get("source_url"):
                        lines.append(f"- File: {implementation['source_url']}")
                    for symbol in implementation.get("symbols", []):
                        lines.extend(["", f"**Implementation scope: `{symbol.get('name')}` ({symbol.get('kind')}, lines {symbol.get('line')}-{symbol.get('end_line')})**", "", "```python", symbol.get("excerpt", ""), "```"])
                for job in incident.get("failed_jobs", []):
                    lines.append(f"- Failed job: {job.get('name')} ({job.get('url') or 'URL unavailable'})")
                    for step in job.get("failed_steps", []):
                        lines.append(f"  - Failed step: {step.get('name')} (#{step.get('number')})")
                for excerpt in incident.get("log_excerpts", []):
                    lines.extend(["", f"**{excerpt.get('job')} / {excerpt.get('step')}**"])
                    if excerpt.get("status") == "truncated":
                        lines.append("Log excerpt omitted because a processing safety limit was reached.")
                    else:
                        lines.extend(["", "```text", excerpt.get("excerpt", ""), "```"])
                if incident.get("evidence_errors"):
                    lines.extend(["", "Evidence retrieval limitations:"])
                    lines.extend(f"- {error}" for error in incident["evidence_errors"])
                lines.append("")
            body = summary.get("body")
            if body:
                excerpt = body.strip()
                if len(excerpt) > 1200:
                    excerpt = excerpt[:1200] + "…"
                lines.extend(["", excerpt])
            lines.append("")
    else:
        lines.extend(["## New activity", "", "No new events were found in this scan.", ""])
    if report.get("discovery_errors"):
        lines.extend(["## Repository selection errors", ""])
        lines.extend(f"- {error}" for error in report["discovery_errors"])
        lines.append("")
    if report["errors"]:
        lines.extend(["## Incomplete scans", ""])
        for error in report["errors"]:
            lines.append(f"- `{error['repository']}` — {error['message']}")
        lines.append("")
    if report.get("alert_deliveries"):
        lines.extend(["## CI alert delivery", ""])
        for delivery in report["alert_deliveries"]:
            lines.append(f"- Run `{delivery.get('run_id')}`: **{delivery.get('status')}**")
            if delivery.get("comment_url"):
                lines.append(f"  - Notification: {delivery['comment_url']}")
            if delivery.get("error"):
                lines.append(f"  - Delivery error: {delivery['error']}")
            if delivery.get("preview"):
                lines.extend(["", "  Preview:", "", "  ```text",
                              *[f"  {line}" for line in delivery["preview"].splitlines()],
                              "  ```"])
        lines.append("")
    if report["warnings"]:
        lines.extend(["## Collection warnings", ""])
        for warning in report["warnings"]:
            lines.append(f"- `{warning['repository']}` — {warning['message']}")
        lines.append("")
    lines.extend([
        "## Collection scope", "",
        "Issue and pull-request updates, issue comments, pull-request reviews and review comments, "
        "and failed GitHub Actions runs. Event records retain source URLs and are deduplicated "
        "using persistent per-repository state.", "",
    ])
    for event in report.get("events", []):
        incident = ((event.get("summary") or {}).get("incident") or {})
        attribution = incident.get("regression_attribution")
        if isinstance(attribution, dict):
            lines.extend(["", "#### Regression attribution", "",
                          f"- Status: {attribution.get('status', 'unknown')}",
                          f"- Causality: {attribution.get('causality', 'not_assessed')}"])
            for candidate in attribution.get("candidates", []):
                lines.append(
                    f"- `{candidate.get('sha')}` — {candidate.get('candidate_class', 'candidate')}; "
                    f"overlap {candidate.get('overlap_type', 'unknown')}; "
                    f"relevance {candidate.get('relevance_score', 'unscored')}; causality not established"
                )
        diagnosis = incident.get("failure_diagnosis")
        if isinstance(diagnosis, dict):
            lines.extend(["", "#### CI failure diagnosis", "",
                          f"- Status: {diagnosis.get('status', 'unknown')}",
                          f"- Classification: {diagnosis.get('classification', 'unknown')}"])
            if diagnosis.get("statement"):
                lines.append(f"- Finding: {diagnosis['statement']}")
            if diagnosis.get("dependency"):
                lines.append(f"- Missing dependency: `{diagnosis['dependency']}`")
            for evidence_item in diagnosis.get("evidence", []):
                lines.append(f"- Log evidence ({evidence_item.get('job') or 'job'} / {evidence_item.get('step') or 'step'}): `{evidence_item.get('excerpt', '')}`")
            for limitation in diagnosis.get("limitations", []):
                lines.append(f"- Limitation: {limitation}")
        findings = incident.get("findings") or {}
        if findings.get("claims"):
            lines.extend(["", "#### Structured findings", ""])
            evidence_by_id = {item["evidence_id"]: item for item in findings.get("evidence", [])}
            for claim in findings["claims"]:
                assessment = claim.get("assessment") or {}
                lines.append(
                    f"- **{claim.get('claim_type')}** ({assessment.get('disposition', 'unassessed')}; "
                    f"confidence: {claim.get('confidence', {}).get('level', 'unassessed')}): "
                    f"{claim.get('statement')}"
                )
                for evidence_id in claim.get("evidence_ids", []):
                    record = evidence_by_id.get(evidence_id, {})
                    if record.get("source_url"):
                        lines.append(f"  - Evidence: {record['source_url']} (collected {record.get('collected_at')})")
    return "\n".join(lines)


def create_issue_comment(full_name: str, issue_number: int, token: str, body: str) -> str:
    """Send one GitHub-native notification as a comment on the configured tracking issue."""
    payload = json.dumps({"body": body}).encode("utf-8")
    request = Request(
        f"{API_ROOT}/repos/{full_name}/issues/{issue_number}/comments",
        data=payload, method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ai-issue-lab-ci-alerts",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message} (issue comment #{issue_number})") from exc
    except URLError as exc:
        raise GitHubAPIError(f"Could not deliver GitHub issue notification: {exc.reason}") from exc
    if not isinstance(result, dict) or not isinstance(result.get("html_url"), str):
        raise GitHubAPIError("GitHub accepted the issue comment but returned no comment URL")
    return result["html_url"]


def format_ci_alert(recipient: str, event: dict[str, Any]) -> str:
    summary = event.get("summary") or {}
    incident = summary.get("incident") or {}
    lines = [
        f"@{recipient} **New CI failure detected**", "",
        f"- Repository: `{event.get('repository')}`",
        f"- Workflow: {incident.get('workflow') or summary.get('workflow') or summary.get('name') or 'unknown'}",
        f"- Run: {incident.get('run_url') or event.get('url') or 'URL unavailable'}",
        f"- Branch / commit: `{incident.get('branch') or summary.get('branch') or 'unknown'}` / `{incident.get('head_sha') or 'unknown'}`",
    ]
    for job in incident.get("failed_jobs", []):
        lines.append(f"- Failed job: **{job.get('name')}** ({job.get('url') or 'URL unavailable'})")
        for step in job.get("failed_steps", []):
            lines.append(f"  - Failed step: {step.get('name')}")
    previous = incident.get("previous_successful_run")
    if previous:
        lines.append(f"- Previous successful run: {previous.get('url')}")
    else:
        lines.append("- Previous successful run: not found")
    if incident.get("evidence_errors"):
        lines.extend(["", "Evidence limitations:"])
        lines.extend(f"- {error}" for error in incident["evidence_errors"])
    lines.extend(["", "Detailed evidence is retained in this workflow run's incident report."])
    return "\n".join(lines)


def deliver_ci_alerts(
    events: list[dict[str, Any]], token: str, alert_repository: str,
    issue_number: int, recipient: str, dry_run: bool,
) -> list[dict[str, Any]]:
    deliveries: list[dict[str, Any]] = []
    for event in events:
        if event.get("kind") != "workflow_failure":
            continue
        delivery: dict[str, Any] = {
            "run_id": (event.get("summary") or {}).get("incident", {}).get("run_id"),
            "recipient": recipient,
        }
        message = format_ci_alert(recipient, event)
        if dry_run:
            delivery["status"] = "dry_run"
            delivery["preview"] = message
        else:
            try:
                delivery["comment_url"] = create_issue_comment(
                    alert_repository, issue_number, token, message,
                )
                delivery["status"] = "sent"
            except GitHubAPIError as exc:
                delivery["status"] = "failed"
                delivery["error"] = str(exc)
        deliveries.append(delivery)
    return deliveries


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "watch-report.json"
    markdown_path = output_dir / "watch-report.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--state-file", type=Path, default=Path("watcher-state.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("watch-report"))
    parser.add_argument("--lookback-hours", type=int, default=24)
    parser.add_argument("--repositories", help="Comma-separated explicit owner/repository allowlist")
    parser.add_argument(
        "--private-local",
        action="store_true",
        help="Allow an explicit private-repository scan into a local-only, permission-restricted report directory",
    )
    return parser.parse_args()


def _prepare_private_local_paths(args: argparse.Namespace) -> None:
    """Require an explicit local destination outside this public repository."""
    if os.environ.get("GITHUB_ACTIONS", "").casefold() == "true":
        raise ValueError("--private-local is disabled in GitHub Actions")
    if not args.repositories:
        raise ValueError("--private-local requires an explicit --repositories allowlist")
    if not args.state_file.is_absolute() or not args.output_dir.is_absolute():
        raise ValueError("--private-local requires absolute --state-file and --output-dir paths")

    repository_root = Path(__file__).resolve().parents[1]
    state_file = args.state_file.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    if state_file.is_relative_to(repository_root) or output_dir.is_relative_to(repository_root):
        raise ValueError("Private report and state paths must be outside the AI Issue Lab repository")
    private_root = state_file.parent
    if output_dir == private_root or not output_dir.is_relative_to(private_root):
        raise ValueError("Private --output-dir must be a child of the --state-file directory")

    private_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(private_root, 0o700)
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(output_dir, 0o700)
    args.state_file = state_file
    args.output_dir = output_dir


def main() -> int:
    args = parse_args()
    private_local = bool(getattr(args, "private_local", False))
    if private_local:
        try:
            _prepare_private_local_paths(args)
        except (OSError, ValueError) as exc:
            print(f"Private repository watch refused: {exc}", file=sys.stderr)
            return 1
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("Repository watch failed: GITHUB_TOKEN is required", file=sys.stderr)
        return 1
    if args.lookback_hours < 1 or args.lookback_hours > 168:
        print("Repository watch failed: lookback hours must be between 1 and 168", file=sys.stderr)
        return 1
    try:
        discovery_errors: list[str] = []
        if args.repositories:
            selected = [item for item in args.repositories.split(",") if item.strip()]
            repositories, discovery_scope, discovery_errors = select_repositories(
                args.owner, token, selected, allow_private=private_local,
            )
        else:
            repositories, discovery_scope = discover_repositories(args.owner, token)
        if args.state_file.exists():
            state = json.loads(args.state_file.read_text(encoding="utf-8"))
        else:
            state = {"schema_version": "1.0", "repositories": {}}
        if not isinstance(state, dict) or not isinstance(state.get("repositories", {}), dict):
            raise ValueError("State file must contain a repositories object")
        repo_states = state.setdefault("repositories", {})
        events: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        for repo in repositories:
            full_name = repo.get("full_name")
            if not isinstance(full_name, str):
                continue
            repo_state = repo_states.setdefault(full_name, {})
            new_events, repo_errors, repo_warnings, _ = scan_repository(full_name, token, repo_state, args.lookback_hours)
            events.extend(new_events)
            errors.extend({"repository": full_name, "message": error} for error in repo_errors)
            warnings.extend({"repository": full_name, "message": warning} for warning in repo_warnings)
        events.sort(key=lambda event: event.get("occurred_at") or "")
        generated_at = utc_now()
        watcher_run_id = os.environ.get("GITHUB_RUN_ID", "")
        record_incident_artifact_index(state, events, watcher_run_id, generated_at)
        state["schema_version"] = "1.1"
        state["last_scan_at"] = generated_at.isoformat()
        args.state_file.parent.mkdir(parents=True, exist_ok=True)
        args.state_file.write_text(
            json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        if private_local:
            os.chmod(args.state_file, 0o600)
        report = {
            "schema_version": "1.1", "owner": args.owner,
            "generated_at": generated_at.isoformat(),
            "watcher_run_id": watcher_run_id or None,
            "artifact_retention_days": 30,
            "repository_count": len(repositories),
            "discovery_scope": discovery_scope,
            "repositories": sorted(repo["full_name"] for repo in repositories if isinstance(repo.get("full_name"), str)),
            "discovery_errors": discovery_errors,
            "events": events, "errors": errors, "warnings": warnings,
            "alert_deliveries": [],
        }
        report_paths = write_report(report, args.output_dir)
        if private_local:
            for report_path in report_paths:
                os.chmod(report_path, 0o600)
    except (GitHubAPIError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Repository watch failed: {exc}", file=sys.stderr)
        return 1
    print(f"Discovered {len(repositories)} repositories; collected {len(events)} new events")
    print(f"Repository selection errors: {len(discovery_errors)}")
    print(f"Incomplete repository scans: {len(errors)}")
    print(f"Collection warnings: {len(warnings)}")
    print(f"JSON report: {args.output_dir / 'watch-report.json'}")
    print(f"Markdown report: {args.output_dir / 'watch-report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
