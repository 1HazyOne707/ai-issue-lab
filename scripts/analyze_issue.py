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

if __package__:
    from .relate_issues import analyze_relationships
else:
    from relate_issues import analyze_relationships

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
MAX_REPOSITORY_ISSUE_PAGES = 5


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
        with urlopen(request, timeout=30) as response:
            payload = response.read()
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
    while True:
        url = (
            f"{API_ROOT}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
            f"/issues/{issue_number}/comments?per_page={PAGE_SIZE}&page={page}"
        )
        page_items = request_json(url, token)
        if not isinstance(page_items, list):
            raise GitHubAPIError(f"Comments page {page} was not a JSON array")
        if any(not isinstance(item, dict) for item in page_items):
            raise GitHubAPIError(f"Comments page {page} contains an invalid item")
        comments.extend(page_items)
        if len(page_items) < PAGE_SIZE:
            break
        page += 1
    return comments


def fetch_repository_issues(
    owner: str, repo: str, token: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch a bounded, most-recently-updated issue sample and report its coverage."""
    issues: list[dict[str, Any]] = []
    pages_fetched = 0
    complete = True
    for page in range(1, MAX_REPOSITORY_ISSUE_PAGES + 1):
        url = (
            f"{API_ROOT}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
            f"/issues?state=all&sort=updated&direction=desc"
            f"&per_page={PAGE_SIZE}&page={page}"
        )
        page_items = request_json(url, token)
        if not isinstance(page_items, list) or any(not isinstance(item, dict) for item in page_items):
            raise GitHubAPIError(f"Repository issues page {page} was not a JSON array of objects")
        pages_fetched += 1
        issues.extend(page_items)
        if len(page_items) < PAGE_SIZE:
            break
        if page == MAX_REPOSITORY_ISSUE_PAGES:
            complete = False

    return issues, {
        "basis": "repository issues ordered by most recently updated",
        "complete": complete,
        "pages_fetched": pages_fetched,
        "page_limit": MAX_REPOSITORY_ISSUE_PAGES,
        "records_fetched": len(issues),
    }


def normalize_markdown_body(body: str) -> str:
    """Decode escaped line separators only when the entire body is single-line text."""
    if "\\n" in body or "\\r" in body:
        if "\n" in body or "\r" in body:
            return body
        return body.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\r")
    return body

def parse_body_sections(body: str) -> list[dict[str, Any]]:
    body = normalize_markdown_body(body)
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
    """Choose substantive issue prose, not heading or relationship metadata."""
    body = normalize_markdown_body(body)
    metadata_heading = re.compile(r"^(?:parent|related|depends on|dependency|duplicate of|blocked by|blocks)\b", re.I)
    metadata_line = re.compile(r"^(?:parent issue|related issues?|depends on|dependency|duplicate of|blocked by|blocks)\s*[:#]", re.I)

    def substantive(content: str) -> str:
        paragraphs = []
        for raw in re.split(r"\n\s*\n", content.strip()):
            candidate = re.sub(r"^\s{0,3}#{1,6}\s+", "", raw.strip())
            candidate = re.sub(r"^>\s*", "", candidate)
            if not candidate or metadata_line.match(candidate):
                continue
            if metadata_heading.match(candidate) and ("#" in candidate or "http" in candidate.lower()):
                continue
            if re.fullmatch(r"(?:[-*+]\s*)?(?:#\d+|https?://\S+|\[[^]]+\]\(https?://[^)]+\))", candidate):
                continue
            paragraphs.append(candidate)
        return "\n\n".join(paragraphs).strip()

    for section in sections:
        if section["heading"].strip().lower() == "summary":
            summary = substantive(section["content"])
            if summary:
                return summary
    for section in sections:
        if metadata_heading.match(section["heading"].strip()):
            continue
        summary = substantive(section["content"])
        if summary:
            return summary
    return substantive(body) or "No issue body provided."


def build_report(
    owner: str,
    repo: str,
    issue_number: int,
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    repository_issues: list[dict[str, Any]] | None = None,
    repository_issue_scope: dict[str, Any] | None = None,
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

    comparison_issues = list(repository_issues or [])
    if not any(item.get("number") == issue_number for item in comparison_issues):
        comparison_issues.append({
            "number": issue_number, "title": issue.get("title"), "body": body,
            "labels": issue.get("labels") or [], "state": issue.get("state"),
            "html_url": issue_url,
        })
    relationship_analysis = analyze_relationships(comparison_issues, issue_number)
    relationship_analysis["comparison_scope"] = repository_issue_scope or {
        "basis": "provided issue set; collection coverage unknown",
        "complete": None,
        "pages_fetched": None,
        "page_limit": None,
        "records_fetched": len(repository_issues or []),
    }

    return {
        "schema_version": "1.0",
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
            "relationships": relationship_analysis,
            "activity": {
                "comment_count": len(comment_records),
                "distinct_commenters": commenters,
                "first_comment_at": comment_records[0]["created_at"] if comment_records else None,
                "last_comment_at": comment_records[-1]["created_at"] if comment_records else None,
            },
        },
        "comments": comment_records,
        "evidence": evidence,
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

    relationships = analysis.get("relationships", {})
    lines.extend(["", "## Related issue candidates", ""])
    candidates = relationships.get("related_issue_candidates", [])
    if candidates:
        for candidate in candidates:
            lines.append(
                f"- [#{candidate['number']} — {candidate['title']}]({candidate.get('url') or source_url}) "
                f"(lexical similarity {candidate['similarity']}; shared terms: {', '.join(candidate['shared_terms'])})"
            )
    else:
        lines.append("No related issue candidates met the lexical-overlap threshold.")
    lines.extend(["", "## Recurring repository terms", ""])
    recurring = relationships.get("recurring_terms", [])
    if recurring:
        lines.extend(f"- `{item['term']}` — present in {item['issue_count']} issues" for item in recurring)
    else:
        lines.append("No recurring terms were identified across the compared issues.")
    scope = relationships.get("comparison_scope", {})
    if scope.get("complete") is True:
        lines.append(
            f"Comparison coverage: complete — {scope.get('records_fetched', 0)} repository records "
            f"across {scope.get('pages_fetched', 0)} page(s)."
        )
    elif scope.get("complete") is False:
        lines.append(
            f"Comparison coverage: partial — reached the {scope.get('page_limit')} page limit "
            f"after fetching {scope.get('records_fetched', 0)} records. Older or less recently "
            "updated issues may not be represented."
        )
    else:
        lines.append("Comparison coverage: unknown for the supplied issue set.")
    lines.append("Candidates are based on weighted title, label, and body overlap; they are not claims of shared root cause.")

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
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        validate_target(args.owner, args.repo, args.issue)
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise ValueError("GITHUB_TOKEN is required")
        issue = fetch_issue(args.owner, args.repo, args.issue, token)
        comments = fetch_comments(args.owner, args.repo, args.issue, token)
        repository_issues, repository_issue_scope = fetch_repository_issues(
            args.owner, args.repo, token
        )
        report = build_report(
            args.owner, args.repo, args.issue, issue, comments,
            repository_issues, repository_issue_scope,
        )
        json_path, markdown_path = write_report(report, args.output_dir)
    except (GitHubAPIError, OSError, ValueError) as exc:
        print(f"Issue analysis failed: {exc}", file=sys.stderr)
        return 1

    print(f"Fetched issue #{args.issue} and {len(comments)} comments")
    print(f"JSON report: {json_path}")
    print(f"Markdown report: {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
