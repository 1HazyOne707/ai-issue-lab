"""Bounded, redacted, read-only GitHub Actions failure evidence collection."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
DEFAULT_MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 100
DEFAULT_MAX_ENTRY_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_EXCERPT_BYTES = 12 * 1024
DEFAULT_MAX_REPORT_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_JOBS = 500
FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
ERROR_MARKER = re.compile(
    r"(?i)(##\[error\]|\btraceback \(most recent call last\)|"
    r"\bassertionerror\b|\bfailed\b|\berror:|"
    r"process completed with exit code [1-9]|npm err!|fatal:)"
)
TOKEN_PATTERNS = [
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "***REDACTED_GITHUB_TOKEN***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***REDACTED_AWS_KEY***"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"), "Bearer ***REDACTED***"),
    (re.compile(r"(?i)(\b(?:token|password|secret|api[_-]?key)\s*[=:]\s*)['\"]?[^\s,'\"]+"), r"\1***REDACTED***"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "***REDACTED_PRIVATE_KEY***"),
]


class GitHubAPIError(RuntimeError):
    pass


class ArchiveLimitError(ValueError):
    pass


class MissingLogsError(RuntimeError):
    pass


class ReportLimitError(ValueError):
    pass


class GitHubClient:
    def __init__(self, token: str, timeout: int = 30):
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        self.token = token
        self.timeout = timeout

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not path.startswith("/") or ".." in path:
            raise ValueError("invalid GitHub API path")
        url = API_ROOT + path + (("?" + urlencode(params)) if params else "")
        request = Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-ci-failure-evidence",
        })
        try:
            with urlopen(request, timeout=self.timeout) as response:
                payload = response.read(2 * 1024 * 1024 + 1)
        except HTTPError as exc:
            try:
                message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
            except Exception:
                message = "unreadable API error"
            raise GitHubAPIError(f"HTTP {exc.code}: {message} ({path})") from exc
        except URLError as exc:
            raise GitHubAPIError(f"GitHub API connection failed: {exc.reason}") from exc
        if len(payload) > 2 * 1024 * 1024:
            raise GitHubAPIError(f"API response exceeds metadata response limit ({path})")
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubAPIError(f"invalid JSON response ({path})") from exc

    def get_jobs(self, owner: str, repo: str, run_id: int, max_jobs: int) -> tuple[list[dict[str, Any]], bool]:
        jobs: list[dict[str, Any]] = []
        page = 1
        complete = True
        while True:
            data = self.get_json(
                f"/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
                {"per_page": PAGE_SIZE, "page": page},
            )
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                raise GitHubAPIError("workflow jobs response missing jobs array")
            batch = data["jobs"]
            if any(not isinstance(item, dict) for item in batch):
                raise GitHubAPIError("workflow jobs response contains invalid items")
            remaining = max_jobs - len(jobs)
            jobs.extend(batch[:remaining])
            if len(batch) > remaining:
                complete = False
                break
            if len(batch) < PAGE_SIZE:
                break
            page += 1
        return jobs, complete

    def download_job_logs(self, owner: str, repo: str, job_id: int, max_bytes: int) -> bytes:
        path = f"/repos/{owner}/{repo}/actions/jobs/{job_id}/logs"
        request = Request(API_ROOT + path, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-ci-failure-evidence",
        })
        try:
            with urlopen(request, timeout=self.timeout) as response:
                content_length = response.headers.get("Content-Length")
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                    raise ArchiveLimitError("job log archive exceeds download byte limit")
                payload = response.read(max_bytes + 1)
        except HTTPError as exc:
            if exc.code in {404, 410}:
                raise MissingLogsError(f"job logs unavailable (HTTP {exc.code})") from exc
            raise GitHubAPIError(f"job log download failed (HTTP {exc.code})") from exc
        except URLError as exc:
            raise GitHubAPIError(f"job log download connection failed: {exc.reason}") from exc
        if len(payload) > max_bytes:
            raise ArchiveLimitError("job log archive exceeds download byte limit")
        return payload


def validate_target(owner: str, repo: str, run_id: int) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError("invalid repository owner")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise ValueError("invalid repository name")
    if run_id < 1:
        raise ValueError("run_id must be positive")


def redact_text(text: str, configured_secrets: list[str] | None = None) -> str:
    result = text
    secrets = sorted({item for item in (configured_secrets or []) if isinstance(item, str) and item}, key=len, reverse=True)
    for secret in secrets:
        result = result.replace(secret, "***REDACTED_CONFIGURED_SECRET***")
    for pattern, replacement in TOKEN_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_value(value: Any, configured_secrets: list[str] | None = None) -> Any:
    """Redact all string leaves, including API metadata as well as log text."""
    if isinstance(value, str):
        return redact_text(value, configured_secrets)
    if isinstance(value, list):
        return [redact_value(item, configured_secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item, configured_secrets) for key, item in value.items()}
    return value


def relevant_excerpt(text: str, max_bytes: int = DEFAULT_MAX_EXCERPT_BYTES) -> dict[str, Any]:
    lines = text.splitlines()
    hits = [index for index, line in enumerate(lines) if ERROR_MARKER.search(line)]
    selected: set[int] = set()
    for hit in hits:
        selected.update(range(max(0, hit - 3), min(len(lines), hit + 4)))
    if not selected:
        selected.update(range(max(0, len(lines) - 30), len(lines)))
    ordered = sorted(selected)
    rendered = "\n".join(f"{index + 1}: {lines[index]}" for index in ordered)
    encoded = rendered.encode("utf-8")
    truncated = len(encoded) > max_bytes
    if truncated:
        encoded = encoded[:max_bytes]
        rendered = encoded.decode("utf-8", errors="replace")
    return {
        "text": rendered,
        "source_line_numbers": [index + 1 for index in ordered],
        "marker_lines": [index + 1 for index in hits],
        "truncated": truncated,
        "excerpt_bytes": len(rendered.encode("utf-8")),
    }


def extract_log_archive(
    archive_bytes: bytes,
    *,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
    max_total_uncompressed_bytes: int = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES,
    max_excerpt_bytes: int = DEFAULT_MAX_EXCERPT_BYTES,
    configured_secrets: list[str] | None = None,
) -> dict[str, Any]:
    if len(archive_bytes) > max_archive_bytes:
        raise ArchiveLimitError("archive exceeds compressed download byte limit")
    try:
        archive = zipfile.ZipFile(io.BytesIO(archive_bytes))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("malformed job log ZIP archive") from exc
    with archive:
        infos = [item for item in archive.infolist() if not item.is_dir()]
        if len(infos) > max_entries:
            raise ArchiveLimitError("archive entry count exceeds limit")
        advertised_total = sum(item.file_size for item in infos)
        if any(item.file_size > max_entry_bytes for item in infos):
            raise ArchiveLimitError("archive contains an entry exceeding per-entry size limit")
        if advertised_total > max_total_uncompressed_bytes:
            raise ArchiveLimitError("archive exceeds total uncompressed size limit")
        entries = []
        actual_total = 0
        for info in infos:
            with archive.open(info, "r") as stream:
                content = stream.read(max_entry_bytes + 1)
            if len(content) > max_entry_bytes:
                raise ArchiveLimitError("decompressed log entry exceeds per-entry size limit")
            actual_total += len(content)
            if actual_total > max_total_uncompressed_bytes:
                raise ArchiveLimitError("decompressed archive exceeds total size limit")
            decoded = content.decode("utf-8", errors="replace")
            redacted = redact_text(decoded, configured_secrets)
            excerpt = relevant_excerpt(redacted, max_excerpt_bytes)
            entries.append({
                "entry_name": info.filename,
                "uncompressed_bytes": len(content),
                "excerpt": excerpt,
                "redaction_applied": True,
            })
    return {
        "archive_bytes": len(archive_bytes),
        "entry_count": len(entries),
        "total_uncompressed_bytes": actual_total,
        "entries": entries,
        "limits": {
            "max_archive_bytes": max_archive_bytes,
            "max_entries": max_entries,
            "max_entry_bytes": max_entry_bytes,
            "max_total_uncompressed_bytes": max_total_uncompressed_bytes,
            "max_excerpt_bytes": max_excerpt_bytes,
        },
    }


def _failed_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    failed = []
    for step in job.get("steps", []) or []:
        if step.get("conclusion") in FAILED_CONCLUSIONS:
            failed.append({
                "number": step.get("number"), "name": step.get("name"),
                "status": step.get("status"), "conclusion": step.get("conclusion"),
                "started_at": step.get("started_at"), "completed_at": step.get("completed_at"),
            })
    return failed


def collect_failure_packet(
    client: Any,
    owner: str,
    repo: str,
    run_id: int,
    *,
    configured_secrets: list[str] | None = None,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
    max_total_uncompressed_bytes: int = DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES,
    max_excerpt_bytes: int = DEFAULT_MAX_EXCERPT_BYTES,
    max_report_bytes: int = DEFAULT_MAX_REPORT_BYTES,
    max_jobs: int = DEFAULT_MAX_JOBS,
) -> dict[str, Any]:
    validate_target(owner, repo, run_id)
    run = client.get_json(f"/repos/{owner}/{repo}/actions/runs/{run_id}")
    if not isinstance(run, dict) or run.get("id") != run_id:
        raise GitHubAPIError("workflow run response identity mismatch")
    jobs, jobs_complete = client.get_jobs(owner, repo, run_id, max_jobs)
    failed_jobs = [
        job for job in jobs
        if job.get("conclusion") in FAILED_CONCLUSIONS or _failed_steps(job)
    ]
    reports = []
    missing_logs = []
    archive_errors = []
    for job in failed_jobs:
        job_record = {
            "id": job.get("id"), "name": job.get("name"), "status": job.get("status"),
            "conclusion": job.get("conclusion"), "started_at": job.get("started_at"),
            "completed_at": job.get("completed_at"), "html_url": job.get("html_url"),
            "failed_steps": _failed_steps(job),
        }
        try:
            archive_bytes = client.download_job_logs(owner, repo, int(job["id"]), max_archive_bytes)
            archive = extract_log_archive(
                archive_bytes, max_archive_bytes=max_archive_bytes,
                max_entries=max_entries, max_entry_bytes=max_entry_bytes,
                max_total_uncompressed_bytes=max_total_uncompressed_bytes,
                max_excerpt_bytes=max_excerpt_bytes, configured_secrets=configured_secrets,
            )
            job_record["logs"] = {"status": "collected", **archive}
        except MissingLogsError as exc:
            job_record["logs"] = {"status": "unavailable", "reason": str(exc)}
            missing_logs.append({"job_id": job.get("id"), "reason": str(exc)})
        except (ArchiveLimitError, ValueError, GitHubAPIError) as exc:
            job_record["logs"] = {"status": "rejected_or_failed", "reason": str(exc)}
            archive_errors.append({"job_id": job.get("id"), "reason": str(exc)})
        reports.append(job_record)

    packet = {
        "schema_version": "1.0",
        "packet_type": "github_actions_failure_evidence",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "repository": f"{owner}/{repo}", "workflow_run_id": run_id,
            "workflow_run_url": run.get("html_url"),
            "head_sha": run.get("head_sha"), "head_branch": run.get("head_branch"),
            "event": run.get("event"), "run_attempt": run.get("run_attempt"),
        },
        "workflow_run": {
            key: run.get(key) for key in (
                "name", "run_number", "run_attempt", "event", "status",
                "conclusion", "created_at", "updated_at", "run_started_at",
            )
        } | {"actor": (run.get("actor") or {}).get("login")},
        "observations": {
            "failed_job_count": len(failed_jobs),
            "failed_jobs": reports,
            "diagnosis": "not_performed",
            "cause_claims": [],
        },
        "completeness": {
            "jobs_complete": jobs_complete,
            "jobs_returned": len(jobs),
            "failed_jobs_with_logs": sum(job.get("logs", {}).get("status") == "collected" for job in reports),
            "missing_logs": missing_logs,
            "archive_errors": archive_errors,
            "limits": {
                "max_archive_bytes": max_archive_bytes, "max_entries": max_entries,
                "max_entry_bytes": max_entry_bytes,
                "max_total_uncompressed_bytes": max_total_uncompressed_bytes,
                "max_excerpt_bytes": max_excerpt_bytes,
                "max_report_bytes": max_report_bytes, "max_jobs": max_jobs,
            },
            "configured_secrets_redacted": True,
            "no_workflow_code_executed": True,
        },
    }
    packet = redact_value(packet, configured_secrets)
    rendered = json.dumps(packet, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    packet_bytes = len(rendered.encode("utf-8"))
    packet["completeness"]["report_bytes"] = packet_bytes
    if packet_bytes > max_report_bytes:
        raise ReportLimitError(f"report exceeds configured size limit ({packet_bytes} > {max_report_bytes})")
    packet["completeness"]["status"] = (
        "complete" if jobs_complete and not missing_logs and not archive_errors else "partial"
    )
    return packet


def render_markdown(packet: dict[str, Any]) -> str:
    source = packet["source"]
    run = packet["workflow_run"]
    out = [
        "# CI failure evidence packet", "",
        f"- Repository: {source['repository']}",
        f"- Workflow run: {source['workflow_run_url'] or source['workflow_run_id']}",
        f"- Head SHA: {source.get('head_sha') or 'unavailable'}",
        f"- Event: {source.get('event') or 'unavailable'}",
        f"- Conclusion: {run.get('conclusion') or 'unavailable'}",
        f"- Evidence completeness: **{packet['completeness']['status']}**", "",
        "> Evidence collection only. No cause was inferred or verified. Workflow commands and repository code were not executed.", "",
    ]
    for job in packet["observations"]["failed_jobs"]:
        out.extend([
            f"## {job.get('name') or job.get('id')}",
            f"- Job ID: {job.get('id')}",
            f"- Conclusion: {job.get('conclusion')}",
        ])
        for step in job["failed_steps"]:
            out.append(f"- Failed step {step.get('number')}: {step.get('name')} ({step.get('conclusion')})")
        logs = job.get("logs", {})
        out.append(f"- Logs: {logs.get('status')}")
        if logs.get("reason"):
            out.append(f"- Log collection reason: {logs['reason']}")
        for entry in logs.get("entries", []):
            out.extend(["", f"### {entry['entry_name']}", "", "~~~text", entry["excerpt"]["text"], "~~~"])
    out.extend(["", "## Collection limits", ""])
    out.extend(f"- {key}: {value}" for key, value in packet["completeness"]["limits"].items())
    out.append("")
    return "\n".join(out)


def write_packet(packet: dict[str, Any], output_dir: Path, max_report_bytes: int) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "ci-failure-evidence.json"
    markdown_path = output_dir / "ci-failure-evidence.md"
    json_text = json.dumps(packet, indent=2, ensure_ascii=False) + "\n"
    markdown_text = render_markdown(packet)
    total_bytes = len(json_text.encode("utf-8")) + len(markdown_text.encode("utf-8"))
    if total_bytes > max_report_bytes:
        raise ReportLimitError(f"JSON and Markdown artifacts exceed report size limit ({total_bytes} > {max_report_bytes})")
    json_path.write_text(json_text, encoding="utf-8")
    markdown_path.write_text(markdown_text, encoding="utf-8")
    return json_path, markdown_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("ci-failure-evidence"))
    parser.add_argument("--max-archive-bytes", type=int, default=DEFAULT_MAX_ARCHIVE_BYTES)
    parser.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    parser.add_argument("--max-entry-bytes", type=int, default=DEFAULT_MAX_ENTRY_BYTES)
    parser.add_argument("--max-total-uncompressed-bytes", type=int, default=DEFAULT_MAX_TOTAL_UNCOMPRESSED_BYTES)
    parser.add_argument("--max-excerpt-bytes", type=int, default=DEFAULT_MAX_EXCERPT_BYTES)
    parser.add_argument("--max-report-bytes", type=int, default=DEFAULT_MAX_REPORT_BYTES)
    args = parser.parse_args(argv)
    if not os.getenv("GITHUB_TOKEN"):
        parser.error("GITHUB_TOKEN is required")
    configured_secrets = [os.environ["GITHUB_TOKEN"]]
    configured_secrets.extend(os.getenv("CI_REDACT_SECRETS", "").splitlines())
    try:
        client = GitHubClient(os.environ["GITHUB_TOKEN"])
        packet = collect_failure_packet(
            client, args.owner, args.repo, args.run_id,
            configured_secrets=configured_secrets,
            max_archive_bytes=args.max_archive_bytes, max_entries=args.max_entries,
            max_entry_bytes=args.max_entry_bytes,
            max_total_uncompressed_bytes=args.max_total_uncompressed_bytes,
            max_excerpt_bytes=args.max_excerpt_bytes,
            max_report_bytes=args.max_report_bytes,
        )
        json_path, markdown_path = write_packet(packet, args.output_dir, args.max_report_bytes)
    except (GitHubAPIError, MissingLogsError, ArchiveLimitError, ReportLimitError, OSError, ValueError) as exc:
        print(f"CI failure evidence collection failed: {exc}", file=sys.stderr)
        return 1
    print(f"Collected evidence for workflow run {args.run_id}: {packet['completeness']['status']}")
    print(f"JSON report: {json_path}")
    print(f"Markdown report: {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
