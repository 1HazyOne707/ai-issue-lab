"""Fetch a GitHub issue and produce a deterministic, evidence-linked report."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from scripts.github_api import (
    RateLimitDeferred, ScanBudget, ScanBudgetExceeded,
    current_budget, read_response_with_rate_limit_retry, use_budget,
)

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub API request or response is invalid."""


def request_json(url: str, token: str) -> Any:
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab",
        },
    )
    try:
        payload = read_response_with_rate_limit_retry(request, timeout=30, opener=urlopen)
    except (ScanBudgetExceeded, RateLimitDeferred):
        raise
    except HTTPError as exc:
        try:
            error_data = json.loads(exc.read().decode("utf-8"))
            message = error_data.get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"GitHub API returned HTTP {exc.code}: {message}") from exc
    except URLError as exc:
        raise GitHubAPIError(f"Could not reach GitHub API: {exc.reason}") from exc

    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError(f"GitHub API returned invalid JSON for {url}") from exc


def validate_target(owner: str, repo: str, issue_number: int) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise ValueError(f"Invalid GitHub repository name: {repo!r}")
    if issue_number < 1:
        raise ValueError("Issue number must be a positive integer")


def fetch_issue(owner: str, repo: str, issue_number: int, token: str) -> dict[str, Any]:
    url = (
        f"{API_ROOT}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/issues/{issue_number}"
    )
    issue = request_json(url, token)
    if not isinstance(issue, dict) or not isinstance(issue.get("title"), str):
        raise GitHubAPIError("GitHub API issue response is missing its title")
    return issue


def fetch_comments(owner: str, repo: str, issue_number: int, token: str) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    page = 1
    budget = current_budget()
    max_pages = budget.max_pages if budget is not None else 100
    while page <= max_pages:
        try:
            if budget is not None:
                budget.consume_page()
            url = (
                f"{API_ROOT}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
                f"/issues/{issue_number}/comments?per_page={PAGE_SIZE}&page={page}"
            )
            page_items = request_json(url, token)
        except (ScanBudgetExceeded, GitHubAPIError) as exc:
            exc.partial_items = comments
            exc.next_page = page
            exc.pages_collected = page - 1
            raise
        if not isinstance(page_items, list):
            exc = GitHubAPIError(f"Comments page {page} was not a JSON array")
            exc.partial_items = comments
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        if any(not isinstance(item, dict) for item in page_items):
            exc = GitHubAPIError(f"Comments page {page} contains an invalid item")
            exc.partial_items = comments
            exc.next_page = page
            exc.pages_collected = page - 1
            raise exc
        comments.extend(page_items)
        if len(page_items) < PAGE_SIZE:
            return comments
        page += 1
    raise ScanBudgetExceeded(
        f"comment pagination reached the {max_pages}-page safety limit",
        resource="pages", partial_items=comments, next_page=page, pages_collected=page - 1,
    )


def parse_body_sections(body: str) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    heading = "Body"
    lines: list[str] = []

    def append_section() -> None:
        content = "\n".join(lines).strip()
        if content or heading != "Body":
            bullets = [
                match.group(1).strip()
                for line in lines
                if (match := re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$", line))
            ]
            sections.append({"heading": heading, "content": content, "bullets": bullets})

    for line in body.splitlines():
        match = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if match:
            append_section()
            heading = match.group(1).strip()
            lines = []
        else:
            lines.append(line)
    append_section()
    return sections


def first_summary(body: str, sections: list[dict[str, Any]]) -> str:
    for section in sections:
        if section["heading"].strip().lower() == "summary" and section["content"]:
            return section["content"]
    for paragraph in re.split(r"\n\s*\n", body.strip()):
        candidate = paragraph.strip()
        if candidate and not candidate.startswith("#"):
            return candidate
    return "No issue body provided."


def build_report(
    owner: str,
    repo: str,
    issue_number: int,
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    collection_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    issue_url = issue.get("html_url", f"https://github.com/{owner}/{repo}/issues/{issue_number}")
    body = issue.get("body") or ""
    sections = parse_body_sections(body)
    ordered_comments = sorted(comments, key=lambda item: item.get("created_at") or "")
    commenters = sorted(
        {
            (comment.get("user") or {}).get("login")
            for comment in ordered_comments
            if (comment.get("user") or {}).get("login")
        }
    )
    labels = [
        label.get("name", "")
        for label in (issue.get("labels") or [])
        if isinstance(label, dict)
    ]

    proposed_work = [
        bullet
        for section in sections
        if "proposed work" in section["heading"].lower()
        for bullet in section["bullets"]
    ]
    acceptance_criteria = [
        bullet
        for section in sections
        if "acceptance criteria" in section["heading"].lower()
        for bullet in section["bullets"]
    ]

    comment_records = []
    evidence = [{"kind": "issue_body", "url": issue_url, "text": body}]
    for comment in ordered_comments:
        user = comment.get("user") or {}
        record = {
            "id": comment.get("id"),
            "author": user.get("login", "unknown"),
            "created_at": comment.get("created_at"),
            "updated_at": comment.get("updated_at"),
            "url": comment.get("html_url"),
            "body": comment.get("body") or "",
        }
        comment_records.append(record)
        evidence.append(
            {"kind": "comment", "id": record["id"], "url": record["url"], "text": record["body"]}
        )

    return {
        "schema_version": "1.1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "owner": owner,
            "repository": repo,
            "issue_number": issue_number,
            "url": issue_url,
        },
        "issue": {
            "title": issue["title"],
            "state": issue.get("state"),
            "state_reason": issue.get("state_reason"),
            "author": (issue.get("user") or {}).get("login"),
            "labels": labels,
            "assignees": [
                user.get("login") for user in (issue.get("assignees") or []) if user.get("login")
            ],
            "milestone": (issue.get("milestone") or {}).get("title"),
            "created_at": issue.get("created_at"),
            "updated_at": issue.get("updated_at"),
            "closed_at": issue.get("closed_at"),
            "body": body,
        },
        "analysis": {
            "summary": first_summary(body, sections),
            "body_sections": sections,
            "proposed_work_items": proposed_work,
            "acceptance_criteria": acceptance_criteria,
            "activity": {
                "comment_count": len(comment_records),
                "distinct_commenters": commenters,
                "first_comment_at": comment_records[0]["created_at"] if comment_records else None,
                "last_comment_at": comment_records[-1]["created_at"] if comment_records else None,
            },
        },
        "comments": comment_records,
        "evidence": evidence,
        "collection": collection_status or {
            "status": "complete",
            "comments_collected": len(comment_records),
        },
    }


def render_markdown(report: dict[str, Any]) -> str:
    issue = report["issue"]
    analysis = report["analysis"]
    source_url = report["source"]["url"]
    lines = [
        f"# Issue analysis: {issue['title']}",
        "",
        f"- Source: {source_url}",
        f"- State: {issue.get('state') or 'unknown'}",
        f"- Author: {issue.get('author') or 'unknown'}",
        f"- Labels: {', '.join(issue.get('labels') or []) or 'none'}",
        f"- Comments: {analysis['activity']['comment_count']}",
        "",
        "## Collection coverage",
        "",
        f"- Status: {(report.get('collection') or {}).get('status', 'unknown')}",
        f"- Comments collected: {(report.get('collection') or {}).get('comments_collected', analysis['activity']['comment_count'])}",
        f"- Comment pages collected: {(report.get('collection') or {}).get('comments_pages_collected', 'unknown')}",
        f"- Next page: {(report.get('collection') or {}).get('next_page', 'none')}",
        f"- Incomplete reason: {(report.get('collection') or {}).get('incomplete_reason', (report.get('collection') or {}).get('deferred_reason', 'none'))}",
        f"- Budget: {(report.get('collection') or {}).get('budget', {}).get('used', {})}",
        "",
        "## Evidence-based summary",
        "",
        analysis["summary"],
        "",
        "## Proposed work extracted from the issue",
        "",
    ]
    lines.extend(f"- {item}" for item in analysis["proposed_work_items"])
    if not analysis["proposed_work_items"]:
        lines.append("No section titled Proposed work was present.")
    lines.extend(["", "## Acceptance criteria extracted from the issue", ""])
    lines.extend(f"- {item}" for item in analysis["acceptance_criteria"])
    if not analysis["acceptance_criteria"]:
        lines.append("No section titled Acceptance criteria was present.")

    lines.extend(["", "## Issue body sections", ""])
    for section in analysis["body_sections"]:
        lines.extend([f"### {section['heading']}", "", section["content"], ""])

    lines.extend(["## Comments", ""])
    for comment in report["comments"]:
        lines.extend(
            [
                f"### {comment['author']} — {comment['created_at'] or 'timestamp unavailable'}",
                "",
                f"Source: {comment['url'] or source_url}",
                "",
                comment["body"] or "(empty comment)",
                "",
            ]
        )
    lines.extend(
        [
            "## Method",
            "",
            "This report is deterministic: it extracts issue metadata, Markdown sections, "
            "bullets, and paginated comments. It does not call an external language model. "
            "Every source body and comment is retained in `report.json` with its source URL.",
            "",
        ]
    )
    return "\n".join(lines)


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "report.json"
    markdown_path = output_dir / "report.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--output-dir", type=Path, default=Path("issue-report"))
    parser.add_argument("--max-requests", type=int, default=200)
    parser.add_argument("--max-pages", type=int, default=50)
    parser.add_argument("--max-repositories", type=int, default=1)
    parser.add_argument("--max-elapsed-seconds", type=float, default=240)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        validate_target(args.owner, args.repo, args.issue)
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        budget = ScanBudget(
            max_requests=args.max_requests,
            max_pages=args.max_pages,
            max_repositories=args.max_repositories,
            max_elapsed_seconds=args.max_elapsed_seconds,
        )
        with use_budget(budget):
            budget.consume_repository()
            issue = fetch_issue(args.owner, args.repo, args.issue, token)
            collection_status: dict[str, Any]
            try:
                comments = fetch_comments(args.owner, args.repo, args.issue, token)
                collection_status = {
                    "status": "complete",
                    "comments_collected": len(comments),
                    "comments_pages_collected": budget.pages,
                    "budget": budget.snapshot(),
                }
            except (ScanBudgetExceeded, GitHubAPIError) as exc:
                comments = getattr(exc, "partial_items", None) or []
                collection_status = {
                    "status": "partial" if comments or isinstance(exc, ScanBudgetExceeded) else "unavailable",
                    "comments_collected": len(comments),
                    "comments_pages_collected": getattr(exc, "pages_collected", None) or 0,
                    "next_page": getattr(exc, "next_page", None),
                    "incomplete_reason": str(exc),
                    "budget": budget.snapshot(),
                }
            report = build_report(
                args.owner, args.repo, args.issue, issue, comments, collection_status,
            )
            json_path, markdown_path = write_report(report, args.output_dir)
    except (GitHubAPIError, ScanBudgetExceeded, RateLimitDeferred, OSError, ValueError) as exc:
        print(f"Issue analysis failed: {exc}", file=sys.stderr)
        return 1

    print(f"Fetched issue #{args.issue} and {len(comments)} comments")
    print(f"Collection status: {report['collection']['status']}")
    print(f"Budget: {json.dumps(report['collection']['budget']['used'], sort_keys=True)}")
    print(f"JSON report: {json_path}")
    print(f"Markdown report: {markdown_path}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
