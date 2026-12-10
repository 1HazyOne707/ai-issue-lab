"""Collect repository activity and emit deduplicated, evidence-linked events."""
from __future__ import annotations

import argparse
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
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from scripts.code_intelligence import analyze_python_source
from scripts.github_api import (
    RateLimitDeferred, ScanBudget, ScanBudgetExceeded, current_budget,
    open_response_with_rate_limit_retry, read_response_with_rate_limit_retry, use_budget,
)
from scripts.evidence_records import build_evidence_bundle, build_evidence_record, build_finding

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
        payload = read_response_with_rate_limit_retry(request, timeout=30, opener=urlopen)
    except (ScanBudgetExceeded, RateLimitDeferred):
        raise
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


def request_bytes(path: str, token: str) -> bytes:
    """Download a GitHub API binary response, following its signed-log redirect."""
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
        with open_response_with_rate_limit_retry(request, timeout=45, opener=urlopen) as response:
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
                budget = current_budget()
                if budget is not None:
                    budget._check_time()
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


def fetch_workflow_jobs(full_name: str, run_id: int, token: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    for page in range(1, max_pages + 1):
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(
                f"/repos/{full_name}/actions/runs/{run_id}/jobs", token,
                {"per_page": PAGE_SIZE, "page": page},
            )
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.partial_items = jobs
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            exc = GitHubAPIError("workflow jobs response is missing jobs array")
            exc.partial_items = jobs
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        page_jobs = [job for job in payload["jobs"] if isinstance(job, dict)]
        jobs.extend(page_jobs)
        if len(page_jobs) < PAGE_SIZE:
            return jobs
    if budget is not None:
        budget.exhausted_reason = budget.exhausted_reason or "pages"
    raise ScanBudgetExceeded(
        f"workflow job pagination reached the {max_pages}-page safety limit",
        resource="pages", partial_items=jobs, next_page=max_pages + 1, pages_collected=max_pages,
    )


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


def extract_failed_log_excerpts(archive: bytes, failed_jobs: list[dict[str, Any]]) -> list[dict[str, str]]:
    if len(archive) > MAX_LOG_ARCHIVE_BYTES:
        raise GitHubAPIError("workflow log archive exceeds the extraction size limit")
    excerpts: list[dict[str, str]] = []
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
                        lines = raw_content.decode("utf-8", errors="replace").splitlines()
                        excerpt = "\n".join(lines[-80:])[-MAX_LOG_EXCERPT_CHARS:]
                        excerpts.append({
                            "job": redact_sensitive_text(job_name),
                            "step": redact_sensitive_text(step_name),
                            "file": redact_sensitive_text(info.filename),
                            "excerpt": redact_sensitive_text(excerpt),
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
    locations: dict[tuple[str, int, str, str, str, str], dict[str, Any]] = {}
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
                location = {
                    "path": raw_path, "line": line_number,
                    "job": excerpt.get("job"), "step": excerpt.get("step"),
                    "log_entry": excerpt.get("file"),
                    "evidence_status": excerpt.get("status") or "available",
                }
                identity = (
                    raw_path, line_number, str(location["job"] or ""),
                    str(location["step"] or ""), str(location["log_entry"] or ""),
                    str(location["evidence_status"]),
                )
                locations.setdefault(identity, location)
                if len(locations) >= 10:
                    return list(locations.values())
    return list(locations.values())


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
        if path.endswith(".py"):
            source_analysis = analyze_python_source(path, source, line_number)
        contexts.append({
            **location, "status": "available", "start_line": start,
            "end_line": end, "source_url": source_url,
            "excerpt": redact_sensitive_text(excerpt),
            "source_analysis": source_analysis,
        })
    return contexts


def fetch_test_candidates(
    full_name: str, token: str, ref_sha: str, changed_files: list[dict[str, Any]],
) -> dict[str, Any]:
    """Locate convention-matched Python tests from the repository tree at a commit."""
    budget = current_budget()
    if budget is not None:
        budget.consume_page()
    payload = request_json(
        f"/repos/{full_name}/git/trees/{quote(ref_sha, safe='')}", token,
        {"recursive": 1},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list):
        raise GitHubAPIError("repository tree response is missing its tree array")
    tree_paths = [
        item.get("path") for item in payload["tree"]
        if isinstance(item, dict) and item.get("type") == "blob" and isinstance(item.get("path"), str)
    ]
    python_tests = [
        path for path in tree_paths
        if path.endswith(".py") and (
            PurePosixPath(path).name.startswith("test_")
            or PurePosixPath(path).name.endswith("_test.py")
        )
    ]
    matches: list[dict[str, Any]] = []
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
        "execution": "not_executed",
    }


def fetch_previous_successful_run(
    full_name: str, token: str, failed_run: dict[str, Any],
) -> dict[str, Any] | None:
    """Find the nearest earlier success on the same workflow and branch within the page budget."""
    workflow_id = failed_run.get("workflow_id")
    branch = failed_run.get("head_branch")
    failed_created = parse_time(failed_run.get("created_at"), utc_now())
    if not workflow_id:
        return None
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    for page in range(1, max_pages + 1):
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(
                f"/repos/{full_name}/actions/workflows/{workflow_id}/runs", token,
                {"branch": branch, "status": "success", "per_page": PAGE_SIZE, "page": page},
            )
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            exc = GitHubAPIError("previous successful workflow runs response is missing workflow_runs array")
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        page_runs = [run for run in payload["workflow_runs"] if isinstance(run, dict)]
        candidates = [
            run for run in page_runs
            if run.get("conclusion") == "success"
            and run.get("id") != failed_run.get("id")
            and (not branch or run.get("head_branch") == branch)
            and parse_time(run.get("created_at"), failed_created) < failed_created
        ]
        if candidates:
            previous = max(candidates, key=lambda run: parse_time(run.get("created_at"), failed_created))
            return {
                "run_id": previous.get("id"), "created_at": previous.get("created_at"),
                "head_sha": previous.get("head_sha"), "head_branch": previous.get("head_branch"),
                "url": previous.get("html_url"), "conclusion": previous.get("conclusion"),
                "pages_searched": page,
            }
        if len(page_runs) < PAGE_SIZE:
            return None
    if budget is not None:
        budget.exhausted_reason = budget.exhausted_reason or "pages"
    raise ScanBudgetExceeded(
        f"previous successful run search reached the {max_pages}-page limit without covering earlier history",
        resource="pages", next_page=max_pages + 1, pages_collected=max_pages,
    )

def fetch_commit_comparison(
    full_name: str, token: str, base_sha: str, head_sha: str,
) -> dict[str, Any]:
    """Fetch a bounded, source-linked diff between the prior success and failed run."""
    if not base_sha or not head_sha:
        raise GitHubAPIError("commit comparison requires both base and head SHAs")
    files: list[dict[str, Any]] = []
    commits: list[dict[str, Any]] = []
    seen_commits: set[str] = set()
    comparison: dict[str, Any] | None = None
    files_status = "complete"
    commits_status = "unavailable"
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 3
    for page in range(1, max_pages + 1):
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(
                f"/repos/{full_name}/compare/{base_sha}...{head_sha}", token,
                {"per_page": PAGE_SIZE, "page": page},
            )
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.partial_items = files
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
            exc = GitHubAPIError("commit comparison response is missing its files array")
            exc.partial_items = files
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        if comparison is None:
            comparison = payload
        page_commits = payload.get("commits")
        if isinstance(page_commits, list):
            commits_status = "complete"
            for item in page_commits:
                if not isinstance(item, dict) or not isinstance(item.get("sha"), str):
                    continue
                sha = item["sha"]
                if sha in seen_commits:
                    continue
                seen_commits.add(sha)
                detail = item.get("commit") if isinstance(item.get("commit"), dict) else {}
                author = detail.get("author") if isinstance(detail.get("author"), dict) else {}
                committer = detail.get("committer") if isinstance(detail.get("committer"), dict) else {}
                commits.append({
                    "sha": sha,
                    "url": item.get("html_url"),
                    "message": redact_sensitive_text(str(detail.get("message") or ""))[:2000],
                    "author_name": redact_sensitive_text(str(author.get("name") or "")),
                    "author_date": author.get("date"),
                    "committer_date": committer.get("date"),
                })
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
        if page == max_pages:
            files_status = "partial_page_limit"
            if budget is not None:
                budget.exhausted_reason = budget.exhausted_reason or "pages"
            if len(page_commits or []) >= PAGE_SIZE:
                commits_status = "partial_page_limit"
    assert comparison is not None
    return {
        "status": comparison.get("status"),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "url": comparison.get("html_url"),
        "ahead_by": comparison.get("ahead_by"),
        "behind_by": comparison.get("behind_by"),
        "total_commits": comparison.get("total_commits"),
        "commits_status": commits_status,
        "commits": commits,
        "files_status": files_status,
        "files": files,
    }


def rank_changed_file_candidates(
    changed_files: list[dict[str, Any]],
    log_excerpts: list[dict[str, Any]],
    repository: str,
    *,
    run_id: int | str | None = None,
    run_url: str | None = None,
    collected_at: str | None = None,
) -> dict[str, Any]:
    """Rank changed files and attach typed, source-linked evidence records."""
    locations = extract_source_locations(log_excerpts, repository)
    by_path: dict[str, list[dict[str, Any]]] = {}
    for location in locations:
        by_path.setdefault(location["path"], []).append(location)

    collected_at = collected_at or utc_now().isoformat()
    ranked = []
    unranked = []
    evidence_records = []
    observations = []
    interpretations = []
    for changed in changed_files:
        filename = changed.get("filename")
        if not isinstance(filename, str) or not filename:
            continue
        matches = by_path.get(filename, [])
        if matches:
            candidate_evidence = []
            for location in matches:
                evidence_status = location.get("evidence_status")
                if evidence_status not in {
                    "available", "unavailable", "redacted", "truncated",
                    "stale", "conflicting", "incomplete",
                }:
                    evidence_status = "incomplete"
                evidence = build_evidence_record(
                    kind="failed_workflow_log_source_location",
                    source={
                        "repository": repository,
                        "workflow_run_id": run_id,
                        "workflow_run_url": run_url,
                        "log_entry": location.get("log_entry"),
                        "job": location.get("job"),
                        "step": location.get("step"),
                        "path": location["path"],
                        "line": location["line"],
                    },
                    provenance="github_actions_failed_job_log_excerpt",
                    collected_at=collected_at,
                    status=evidence_status,
                )
                evidence_records.append(evidence)
                candidate_evidence.append(evidence)
                observations.append(build_finding(
                    finding_type="observation",
                    claim=(
                        f"Failed-run log excerpt references {location['path']} "
                        f"at line {location['line']}."
                    ),
                    evidence_refs=[evidence["evidence_id"]],
                    confidence={
                        "level": "high",
                        "basis": "file-and-line reference parsed directly from a failed-job log excerpt",
                        "scope": "log_reference_only",
                    },
                    created_at=collected_at,
                    limitations=["A log reference does not establish that the referenced code caused the failure."],
                ))
            interpretation = build_finding(
                finding_type="derived_result",
                claim=f"Changed file {filename} overlaps a source path referenced by the failed-run logs.",
                evidence_refs=[item["evidence_id"] for item in candidate_evidence],
                confidence={
                    "level": "high",
                    "basis": "exact repository-relative path equality between changed-file metadata and failed-log source locations",
                    "scope": "path_overlap_only",
                },
                created_at=collected_at,
                limitations=["Path overlap identifies an investigation candidate; it is not causal proof."],
            )
            interpretations.append(interpretation)
            ranked.append({
                "filename": filename,
                "evidence": "exact_changed_file_path_in_failed_log_source_location",
                "matched_reference_count": len(matches),
                "source_locations": matches,
                "evidence_refs": [item["evidence_id"] for item in candidate_evidence],
                "finding_id": interpretation["finding_id"],
                "certainty": "observed_path_overlap_not_causation",
            })
        else:
            unranked.append({
                "filename": filename,
                "reason": "no_exact_failed_log_source_location_match",
            })

    ranked.sort(key=lambda item: (-item["matched_reference_count"], item["filename"]))
    for rank, candidate in enumerate(ranked, start=1):
        candidate["rank"] = rank
    bundle = build_evidence_bundle(
        evidence=evidence_records,
        observations=observations,
        interpretations=interpretations,
        recommendations=[],
    )
    return {
        "status": "ranked_candidates_available" if ranked else "insufficient_failure_path_evidence",
        "ranking_basis": "exact_repository_relative_path_overlap_with_failed_log_source_locations",
        "ranked_candidates": ranked,
        "unranked_changed_files": sorted(unranked, key=lambda item: item["filename"]),
        "finding_bundle": bundle,
        "causality_established": False,
    }


def build_ci_incident(full_name: str, token: str, run: dict[str, Any]) -> dict[str, Any]:
    """Build a source-linked incident record; evidence retrieval failures remain explicit."""
    run_id = run.get("id")
    incident: dict[str, Any] = {
        "run_id": run_id, "workflow_id": run.get("workflow_id"),
        "workflow": (run.get("workflow") or {}).get("name") or run.get("name"),
        "conclusion": run.get("conclusion"), "branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"), "created_at": run.get("created_at"),
        "run_url": run.get("html_url"), "failed_jobs": [], "log_excerpts": [],
        "jobs_next_page": None, "jobs_pages_collected": None,
        "previous_successful_run": None, "previous_successful_run_search": {"status": "not_attempted"},
        "evidence_errors": [],
    }
    try:
        jobs = fetch_workflow_jobs(full_name, int(run_id), token)
        incident["failed_jobs"] = [
            {
                "job_id": job.get("id"), "name": job.get("name"),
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
        logs_deferred = False
        for job in jobs:
            if job.get("conclusion") not in FAILURE_CONCLUSIONS or not job.get("id"):
                continue
            try:
                archive = request_bytes(f"/repos/{full_name}/actions/jobs/{job['id']}/logs", token)
                incident["log_excerpts"].extend(extract_failed_log_excerpts(archive, [job]))
            except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred) as exc:
                logs_failed = True
                incident["evidence_errors"].append(f"logs for job {job.get('name')}: {exc}")
                if isinstance(exc, (ScanBudgetExceeded, RateLimitDeferred)):
                    logs_deferred = True
                    break
        available_logs = any(item.get("status") == "available" for item in incident["log_excerpts"])
        truncated_logs = any(item.get("status") == "truncated" for item in incident["log_excerpts"])
        incident["logs_status"] = (
            "partial" if logs_deferred and incident["log_excerpts"]
            else "deferred" if logs_deferred
            else "retrieved" if available_logs and not truncated_logs and not logs_failed
            else "partial" if available_logs
            else "truncated" if truncated_logs
            else "unavailable"
        )
    except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred, ValueError, TypeError) as exc:
        partial_jobs = getattr(exc, "partial_items", None)
        if getattr(exc, "next_page", None) is not None:
            incident["jobs_next_page"] = exc.next_page
            incident["jobs_pages_collected"] = getattr(exc, "pages_collected", None)
        if partial_jobs:
            incident["failed_jobs"] = [
                {
                    "job_id": job.get("id"), "name": job.get("name"),
                    "conclusion": job.get("conclusion"), "url": job.get("html_url"),
                    "failed_steps": [
                        {
                            "name": step.get("name"), "number": step.get("number"),
                            "conclusion": step.get("conclusion"),
                            "started_at": step.get("started_at"),
                            "completed_at": step.get("completed_at"),
                        }
                        for step in job.get("steps", []) if isinstance(step, dict)
                        and step.get("conclusion") in FAILURE_CONCLUSIONS
                    ],
                }
                for job in partial_jobs if job.get("conclusion") in FAILURE_CONCLUSIONS
            ]
            incident["jobs_status"] = "partial"
        else:
            incident["jobs_status"] = "failed"
        incident["logs_status"] = "not_attempted"
        incident["evidence_errors"].append(f"failed job details: {exc}")
    incident["commit_comparison"] = None
    incident["source_contexts"] = []
    incident["source_context_status"] = "not_attempted"
    incident["test_candidates"] = None
    incident["test_candidate_status"] = "not_attempted"
    try:
        incident["previous_successful_run"] = fetch_previous_successful_run(full_name, token, run)
        previous = incident["previous_successful_run"]
        if previous:
            incident["previous_successful_run_search"] = {
                "status": "matched", "pages_searched": previous.get("pages_searched"),
            }
        elif run.get("workflow_id"):
            incident["previous_successful_run_search"] = {"status": "complete_no_match"}
        else:
            incident["previous_successful_run_search"] = {"status": "unavailable_missing_workflow_id"}
        incident["comparison_status"] = "matched" if previous else "no_prior_successful_run_found"
        if previous and previous.get("head_sha") and incident.get("head_sha"):
            try:
                incident["commit_comparison"] = fetch_commit_comparison(
                    full_name, token, str(previous["head_sha"]), str(incident["head_sha"]),
                )
                incident["commit_comparison_status"] = incident["commit_comparison"]["files_status"]
            except ScanBudgetExceeded as exc:
                incident["commit_comparison"] = {
                    "base_sha": previous["head_sha"],
                    "head_sha": incident["head_sha"],
                    "files_status": "partial_budget",
                    "files": exc.partial_items or [],
                    "commits_status": "partial_or_unavailable",
                    "commits": [],
                    "next_page": exc.next_page,
                    "pages_collected": exc.pages_collected,
                }
                incident["commit_comparison_status"] = "partial_budget"
                incident["evidence_errors"].append(f"commit diff since previous success: {exc}")
            except GitHubAPIError as exc:
                partial_files = getattr(exc, "partial_items", None)
                if partial_files is not None:
                    incident["commit_comparison"] = {
                        "base_sha": previous["head_sha"],
                        "head_sha": incident["head_sha"],
                        "files_status": "partial_api_error",
                        "files": partial_files,
                        "commits_status": "partial_or_unavailable",
                        "commits": [],
                        "next_page": getattr(exc, "next_page", None),
                        "pages_collected": getattr(exc, "pages_collected", None),
                    }
                    incident["commit_comparison_status"] = "partial_api_error"
                else:
                    incident["commit_comparison_status"] = "failed"
                incident["evidence_errors"].append(f"commit diff since previous success: {exc}")
            except RateLimitDeferred as exc:
                incident["commit_comparison_status"] = "failed"
                incident["evidence_errors"].append(f"commit diff since previous success: {exc}")
        else:
            incident["commit_comparison_status"] = "unavailable_missing_sha"
        changed_files = (incident.get("commit_comparison") or {}).get("files", [])
        if incident.get("head_sha") and changed_files:
            try:
                incident["test_candidates"] = fetch_test_candidates(
                    full_name, token, str(incident["head_sha"]), changed_files,
                )
                incident["test_candidate_status"] = incident["test_candidates"]["status"]
            except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred) as exc:
                incident["test_candidate_status"] = (
                    "deferred_budget" if isinstance(exc, ScanBudgetExceeded) else "failed"
                )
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
            except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred) as exc:
                incident["source_context_status"] = (
                    "deferred_budget" if isinstance(exc, ScanBudgetExceeded) else "failed"
                )
                incident["evidence_errors"].append(f"source context at failed commit: {exc}")
        else:
            incident["source_context_status"] = "no_log_excerpts_or_failed_sha"
    except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred) as exc:
        incident["comparison_status"] = "failed"
        incident["commit_comparison_status"] = "not_attempted"
        if getattr(exc, "next_page", None) is not None:
            incident["previous_successful_run_search"] = {
                "status": "partial", "next_page": exc.next_page,
                "pages_collected": getattr(exc, "pages_collected", None), "reason": str(exc),
            }
        else:
            incident["previous_successful_run_search"] = {"status": "failed", "reason": str(exc)}
        incident["evidence_errors"].append(f"previous successful run comparison: {exc}")

    if (incident.get("previous_successful_run_search") or {}).get("status") == "complete_no_match":
        incident["regression_attribution_status"] = "insufficient_history_no_prior_successful_run"
        incident["regression_file_candidates"] = {
            "status": "insufficient_history", "ranked_candidates": [],
            "unranked_changed_files": [], "causality_established": False,
        }
    elif not incident.get("previous_successful_run") or not isinstance(incident.get("commit_comparison"), dict):
        incident["regression_attribution_status"] = "unavailable_commit_comparison"
        incident["regression_file_candidates"] = {
            "status": "comparison_unavailable", "ranked_candidates": [],
            "unranked_changed_files": [], "causality_established": False,
        }
    else:
        incident["regression_file_candidates"] = rank_changed_file_candidates(
            incident["commit_comparison"].get("files", []),
            incident.get("log_excerpts", []), full_name,
            run_id=run_id, run_url=run.get("html_url"),
        )
        incident["regression_attribution_status"] = incident["regression_file_candidates"]["status"]
    incident["finding_bundle"] = (
        incident.get("regression_file_candidates", {}).get("finding_bundle")
        or build_evidence_bundle(
            evidence=[], observations=[], interpretations=[], recommendations=[],
        )
    )
    return incident


def collection(path: str, token: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    query = dict(params or {})
    query.setdefault("per_page", PAGE_SIZE)
    items: list[dict[str, Any]] = []
    page = 1
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    while page <= max_pages:
        try:
            if budget is not None:
                budget.consume_page()
            query["page"] = page
            payload = request_json(path, token, query)
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.partial_items = items
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            exc = GitHubAPIError(f"Expected an array of objects ({path}, page {page})")
            exc.partial_items = items
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        items.extend(payload)
        if len(payload) < PAGE_SIZE:
            return items
        page += 1
    if budget is not None:
        budget.exhausted_reason = budget.exhausted_reason or "pages"
    raise ScanBudgetExceeded(
        f"pagination page budget reached for {path}",
        resource="pages", partial_items=items, next_page=page, pages_collected=page - 1,
    )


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
    owner: str, token: str, selected: list[str],
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Resolve only explicitly selected repositories; inaccessible targets are reported."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    repositories: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    budget = current_budget()
    max_selections = budget.max_repositories if budget is not None else 100
    for index, raw_name in enumerate(selected):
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
        if len(seen) >= max_selections:
            remaining = len(selected) - index
            errors.append(
                f"Repository selection reached the configured limit; {remaining} remaining selection(s) were deferred."
            )
            break
        seen.add(full_name.casefold())
        try:
            repo = request_json(f"/repos/{full_name}", token)
        except ScanBudgetExceeded:
            errors.append("Repository selection was incomplete because the scan budget was exhausted.")
            break
        except GitHubAPIError:
            # A 404 may mean a private repository hidden from this token. Do not
            # echo the selected name or API path into a public workflow report.
            errors.append("A selected repository was inaccessible or unauthorized; selection skipped.")
            continue
        if not isinstance(repo, dict) or repo.get("full_name", "").casefold() != full_name.casefold():
            errors.append("GitHub returned an unexpected repository record; selection skipped.")
            continue
        if repo.get("private", False):
            # Do not disclose private repository names in public artifacts or summaries.
            errors.append("A private repository selection was skipped because this public workflow publishes reports and artifacts.")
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
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    for page in range(1, max_pages + 1):
        try:
            if budget is not None:
                budget.consume_page()
            payload = request_json(
                f"/repos/{full_name}/actions/runs", token,
                {"per_page": PAGE_SIZE, "page": page},
            )
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            warnings.append(f"workflow run coverage incomplete at page {page}: {exc}")
            exc.partial_items = runs
            exc.next_page = page
            exc.pages_collected = page - 1
            break
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            exc = GitHubAPIError("workflow runs response is missing workflow_runs array")
            warnings.append(f"workflow run coverage incomplete at page {page}: {exc}")
            exc.partial_items = runs
            exc.next_page = page
            exc.pages_collected = page - 1
            break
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
        if budget is not None:
            budget.exhausted_reason = budget.exhausted_reason or "pages"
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
    summary: dict[str, Any],
) -> None:
    key = f"{repo}:{event_key(kind, item_id, updated_at)}"
    if key in seen:
        return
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
    budget = current_budget()
    now = utc_now()
    previous = parse_time(repo_state.get("last_successful_scan"), now - timedelta(hours=lookback_hours))
    since = (previous - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    seen = repo_state.setdefault("seen", {})
    if not isinstance(seen, dict):
        seen = {}
        repo_state["seen"] = seen

    def attempt(label: str, operation):
        nonlocal complete
        budget = current_budget()
        if budget is not None and budget.exhausted:
            complete = False
            warnings.append(
                f"{label}: skipped because the global {budget.exhausted_reason or 'elapsed_time'} budget was exhausted"
            )
            return None
        try:
            return operation()
        except ScanBudgetExceeded as exc:
            complete = False
            errors.append(f"{label}: {exc}")
            if exc.partial_items is not None:
                warnings.append(
                    f"{label}: partial coverage; {len(exc.partial_items)} item(s) collected, "
                    f"next page {exc.next_page or 'unknown'} deferred"
                )
                return exc.partial_items
            return None
        except (GitHubAPIError, RateLimitDeferred, OSError, ValueError) as exc:
            complete = False
            errors.append(f"{label}: {exc}")
            partial_items = getattr(exc, "partial_items", None)
            if partial_items is not None:
                warnings.append(
                    f"{label}: partial coverage; {len(partial_items)} item(s) collected, "
                    f"next page {getattr(exc, 'next_page', None) or 'unknown'} deferred"
                )
                return partial_items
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
                        for review in reviews:
                            record_event(
                                events, seen, full_name, "pull_request_review", review.get("id"),
                                review.get("submitted_at"), review.get("submitted_at"),
                                review.get("html_url") or pull.get("html_url"),
                                {
                                    "pull_request": number, "state": review.get("state"),
                                    "author": compact_user(review.get("user")), "body": review.get("body") or "",
                                },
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

    try:
        runs, run_warnings = fetch_workflow_runs(full_name, token, previous)
        warnings.extend(run_warnings)
        if run_warnings:
            complete = False
    except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred) as exc:
        if "HTTP 403" in str(exc) or "HTTP 404" in str(exc):
            complete = False
            warnings.append(f"workflow runs are not accessible with this token: {exc}")
            runs = []
        else:
            complete = False
            errors.append(f"workflow runs: {exc}")
            runs = []
    for run in runs:
        updated = parse_time(run.get("updated_at"), now)
        if updated < previous or run.get("conclusion") not in FAILURE_CONCLUSIONS:
            continue
        failure_key = f"{full_name}:{event_key('workflow_failure', run.get('id'), run.get('updated_at'))}"
        if failure_key in seen:
            continue
        incident = build_ci_incident(full_name, token, run)
        record_event(
            events, seen, full_name, "workflow_failure", run.get("id"), run.get("updated_at"),
            run.get("created_at"), run.get("html_url"),
            {
                "name": run.get("name"), "workflow": (run.get("workflow") or {}).get("name"),
                "status": run.get("status"), "conclusion": run.get("conclusion"),
                "branch": run.get("head_branch"), "event": run.get("event"),
                "incident": incident,
            },
        )
        if budget is not None and budget.exhausted:
            complete = False
            warnings.append(
                f"remaining workflow failure details deferred because the global "
                f"{budget.exhausted_reason or 'elapsed_time'} budget was exhausted"
            )
            break

    if complete:
        repo_state["last_successful_scan"] = now.isoformat()
    cutoff = (now - timedelta(days=90)).isoformat()
    for key, timestamp in list(seen.items()):
        if not isinstance(timestamp, str) or timestamp < cutoff:
            del seen[key]
    return events, errors, warnings, complete


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Repository activity report", "",
        f"- Owner: `{report['owner']}`",
        f"- Generated: `{report['generated_at']}`",
        f"- Repositories discovered: {report['repository_count']}",
        f"- Repositories scanned: {report.get('scanned_repository_count', report['repository_count'])}",
        f"- Scan status: {report.get('scan_status', 'unknown')}",
        f"- New events: {len(report['events'])}",
        f"- Repository discovery scope: `{report['discovery_scope']}`",
        f"- Repositories with incomplete scans: {len(report['errors'])}",
        f"- Collection warnings: {len(report['warnings'])}",
        f"- Budget used: {json.dumps((report.get('budget') or {}).get('used', {}), sort_keys=True)}", "",
    ]
    scanned_repositories = report.get("scanned_repositories", report["repositories"])
    lines.extend(["## Repositories scanned", ""])
    lines.extend(f"- `{name}`" for name in scanned_repositories)
    lines.append("")
    if report.get("deferred_repositories"):
        lines.extend(["## Deferred repositories", ""])
        lines.extend(f"- `{name}`" for name in report["deferred_repositories"])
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
            incident = summary.get("incident")
            if isinstance(incident, dict):
                lines.extend(["", "#### CI incident evidence", "",
                              f"- Failed run: {incident.get('run_url') or 'URL unavailable'}",
                              f"- Jobs detail: {incident.get('jobs_status', 'unknown')}",
                              f"- Log collection: {incident.get('logs_status', 'unknown')}",
                              f"- Log excerpts: {len(incident.get('log_excerpts', []))}",
                              f"- Previous successful run: {(incident.get('previous_successful_run') or {}).get('url') or 'not found'}",
                              f"- Previous-success search: {(incident.get('previous_successful_run_search') or {}).get('status', 'unknown')}",
                              f"- Jobs pagination next page: {incident.get('jobs_next_page') or 'none'}",
                              f"- Commit diff status: {incident.get('commit_comparison_status', 'not_attempted')}"])
                previous_search = incident.get("previous_successful_run_search") or {}
                if previous_search.get("next_page"):
                    lines.append(f"- Previous-success search next page: {previous_search['next_page']}")
                commit_comparison = incident.get("commit_comparison")
                if isinstance(commit_comparison, dict):
                    lines.extend([f"- Commit comparison: {commit_comparison.get('url') or 'URL unavailable'}",
                                  f"- Commits in revision window: {len(commit_comparison.get('commits', []))} ({commit_comparison.get('commits_status', 'unknown')})",
                                  f"- Changed files: {len(commit_comparison.get('files', []))}"])
                    if commit_comparison.get("next_page"):
                        lines.append(f"- Commit comparison next page: {commit_comparison['next_page']}")
                    for commit in commit_comparison.get("commits", []):
                        message = commit.get("message", "").splitlines()
                        summary = message[0] if message else "message unavailable"
                        lines.append(
                            f"  - Commit {commit.get('sha', '')[:12]}: {summary} "
                            f"({commit.get('author_date') or 'date unavailable'})"
                        )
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
                candidates = incident.get("regression_file_candidates")
                lines.append(f"- Regression attribution: {incident.get('regression_attribution_status', 'not_attempted')}")
                if isinstance(candidates, dict):
                    lines.append("- Ranked changed-file candidates (path overlap is evidence, not proof):")
                    for candidate in candidates.get("ranked_candidates", []):
                        lines.append(
                            f"  - Rank {candidate['rank']}: {candidate['filename']} "
                            f"({candidate['matched_reference_count']} failed-log source reference(s))"
                        )
                    for candidate in candidates.get("unranked_changed_files", []):
                        lines.append(f"  - Unranked: {candidate['filename']} ({candidate['reason']})")
                bundle = incident.get("finding_bundle")
                if isinstance(bundle, dict):
                    lines.append("- Typed evidence findings:")
                    for observation in bundle.get("observations", []):
                        lines.append(
                            f"  - Observation: {observation['claim']} "
                            f"(confidence {observation['confidence']['level']}; collected {observation['created_at']})"
                        )
                    for interpretation in bundle.get("interpretations", []):
                        lines.append(
                            f"  - Interpretation: {interpretation['claim']} "
                            f"(confidence {interpretation['confidence']['level']}; "
                            f"evidence refs {len(interpretation['evidence_refs'])})"
                        )
                    for evaluation in bundle.get("evaluations", []):
                        lines.append(f"  - Evidence validation: {evaluation['status']} ({len(evaluation['issues'])} issue(s))")
                lines.append(f"- Test candidate discovery: {incident.get('test_candidate_status', 'not_attempted')}")
                test_candidates = incident.get("test_candidates")
                if isinstance(test_candidates, dict):
                    lines.append(f"- Python test files in repository tree: {test_candidates.get('python_test_file_count', 0)}")
                    for candidate in test_candidates.get("matches", []):
                        lines.append(f"  - `{candidate['source_file']}` → `{candidate['test_file']}` (filename convention only; not executed)")
                lines.append(f"- Source context: {incident.get('source_context_status', 'not_attempted')}")
                for source_context in incident.get("source_contexts", []):
                    lines.extend(["", f"**Source: `{source_context.get('path')}` line {source_context.get('line')}**"])
                    if source_context.get("source_url"):
                        lines.append(f"- File: {source_context['source_url']}")
                    if source_context.get("excerpt"):
                        lines.extend(["", "```text", source_context["excerpt"], "```"])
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
    parser.add_argument("--max-requests", type=int, default=1200)
    parser.add_argument("--max-pages", type=int, default=400)
    parser.add_argument("--max-repositories", type=int, default=50)
    parser.add_argument("--max-elapsed-seconds", type=float, default=540)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("Repository watch failed: GITHUB_TOKEN is required", file=sys.stderr)
        return 1
    if args.lookback_hours < 1 or args.lookback_hours > 168:
        print("Repository watch failed: lookback hours must be between 1 and 168", file=sys.stderr)
        return 1
    try:
        budget = ScanBudget(
            max_requests=args.max_requests,
            max_pages=args.max_pages,
            max_repositories=args.max_repositories,
            max_elapsed_seconds=args.max_elapsed_seconds,
        )
    except ValueError as exc:
        print(f"Repository watch failed: {exc}", file=sys.stderr)
        return 1

    try:
        with use_budget(budget):
            discovery_errors: list[str] = []
            discovery_status = "complete"
            if args.repositories:
                selected = [item for item in args.repositories.split(",") if item.strip()]
                repositories, discovery_scope, discovery_errors = select_repositories(
                    args.owner, token, selected,
                )
                if budget.exhausted or discovery_errors:
                    discovery_status = "partial"
            else:
                try:
                    repositories, discovery_scope = discover_repositories(args.owner, token)
                except ScanBudgetExceeded as exc:
                    repositories = exc.partial_items or []
                    discovery_scope = "public_owner_partial"
                    discovery_errors.append(str(exc))
                    discovery_status = "partial"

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
            deferred_repositories: list[str] = []
            scanned_repositories: list[str] = []
            for index, repo in enumerate(repositories):
                full_name = repo.get("full_name")
                if not isinstance(full_name, str):
                    continue
                if budget.exhausted:
                    deferred_repositories.extend(
                        item.get("full_name") for item in repositories[index:]
                        if isinstance(item.get("full_name"), str)
                    )
                    break
                try:
                    budget.consume_repository()
                except ScanBudgetExceeded:
                    deferred_repositories.extend(
                        item.get("full_name") for item in repositories[index:]
                        if isinstance(item.get("full_name"), str)
                    )
                    break
                scanned_repositories.append(full_name)
                repo_state = repo_states.setdefault(full_name, {})
                new_events, repo_errors, repo_warnings, _ = scan_repository(
                    full_name, token, repo_state, args.lookback_hours,
                )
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
            args.state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            report = {
                "schema_version": "1.2", "owner": args.owner,
                "generated_at": generated_at.isoformat(),
                "watcher_run_id": watcher_run_id or None,
                "artifact_retention_days": 30,
                "repository_count": len(repositories),
                "scanned_repository_count": len(scanned_repositories),
                "scanned_repositories": scanned_repositories,
                "deferred_repositories": deferred_repositories,
                "discovery_status": discovery_status,
                "discovery_scope": discovery_scope,
                "repositories": sorted(
                    repo["full_name"] for repo in repositories
                    if isinstance(repo.get("full_name"), str)
                ),
                "discovery_errors": discovery_errors,
                "events": events, "errors": errors, "warnings": warnings,
                "budget": budget.snapshot(),
                "scan_status": (
                    "partial" if discovery_status != "complete" or discovery_errors or deferred_repositories or errors or warnings or budget.exhausted
                    else "complete"
                ),
                "alert_deliveries": [],
            }
            write_report(report, args.output_dir)
    except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Repository watch failed: {exc}", file=sys.stderr)
        return 1
    print(f"Discovered {len(repositories)} repositories; scanned {len(scanned_repositories)}; collected {len(events)} new events")
    print(f"Deferred repositories: {len(deferred_repositories)}")
    print(f"Incomplete repository scans: {len(errors)}")
    print(f"Collection warnings: {len(warnings)}")
    print(f"Scan status: {report['scan_status']}")
    print(f"Budget: {json.dumps(report['budget']['used'], sort_keys=True)}")
    print(f"JSON report: {args.output_dir / 'watch-report.json'}")
    print(f"Markdown report: {args.output_dir / 'watch-report.md'}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
